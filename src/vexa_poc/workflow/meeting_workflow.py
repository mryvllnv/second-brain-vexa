"""
MeetingWorkflow -- the LangGraph workflow behind the Slack "send Vexa to this meeting?" reminder.

Structured after second-brain-structured-prototype's coordinator.py (TypedDict state, plain node
functions, StateGraph, a thin invoke wrapper) as a STYLE REFERENCE ONLY -- nothing here imports
from that project or depends on it.

Three small graphs instead of one big one, because each is triggered by a different real-world
event rather than a single request/response turn:

  - prompt graph: one meeting the poller found "starting soon" -> build the Slack card -> post it
    -> mark prompted. Invoked once per new meeting per poller tick.
  - dispatch graph: someone clicked "Yes" in Slack (or @mentioned the bot to retrigger one) ->
    POST /bots -> register a watch for the outcome check -> reply. Invoked from SlackMeetingBot's
    button/mention handlers.
  - outcome graph: one watched meeting -> check whether it's finished and whether a recording was
    actually saved -> update the card -> drop the watch. Invoked once per watched meeting per
    poller tick (a no-op until it's actually terminal), OR immediately via
    check_and_report_outcome_now() when WebhookServer's optional receiver gets a meeting.completed
    event -- see that module's docstring for why it's strictly additive to, never a replacement
    for, this poller.

None of this needs LangGraph's checkpointing/interrupt machinery -- each graph is a short, fully
synchronous chain with no pause-and-resume *inside* it. The real waiting happens *between* graph
invocations, driven by this class's poller loop and by Slack's own event delivery.

Run the poller:

    python -m vexa_poc.workflow.meeting_workflow
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from typing import TypedDict

import certifi

# Must happen before slack_sdk (or anything else) opens an HTTPS connection -- see this project's
# README for why (Homebrew Python installs often can't find a CA bundle on their own).
os.environ.setdefault("SSL_CERT_FILE", certifi.where())

from langgraph.graph import END, StateGraph
from slack_sdk import WebClient

from ..vexa.api_client import VexaClient
from ..core.exceptions import VexaAPIError
from ..core.models import Meeting
from ..core.settings import Settings
from ..slack.cards import MeetingCardFormatter as Cards
from ..vexa.transcripts import TranscriptDownloader
from ..core.watch_state import WatchStateStore

# How far past a meeting's scheduled start we'll still prompt for it -- without this, a
# "scheduled" meeting left over from days of testing would get prompted the very first time this
# loop runs. Mirrors Vexa's own AUTO_JOIN_GRACE_S (default 10 minutes) "never joined hours late"
# policy.
GRACE_MINUTES = 10

# Statuses meaning "dispatched, but never actually got into the meeting" -- the set
# report_and_stop_stuck_admissions_once() applies stuck_admission_timeout_minutes to. Deliberately
# excludes "active"/"stopping" (the bot legitimately got in) and the terminal statuses (already
# handled by the normal outcome-check path).
PRE_ACTIVE_STATUSES = {"requested", "joining", "awaiting_admission", "needs_help"}

# Meeting statuses where sending another bot doesn't make sense -- only while a bot is actually
# on the way/in the meeting right now. Both "failed" and "completed" are deliberately NOT in this
# set and ARE retriggerable: Vexa's "completed" only means this bot's own session ended (it could
# have been kicked, hit silence auto-leave, etc.) -- it is NOT proof the real meeting is over on
# the host's side, and this project has no way to know that except by trying to get back in. A
# retrigger against a meeting that's genuinely over will itself end up stuck in
# PRE_ACTIVE_STATUSES (never admitted) and get caught + reported by
# report_and_stop_stuck_admissions_once() -- that failure, not this status check, is what should
# tell the requester the meeting has actually ended.
ALREADY_HANDLED_STATUSES = {
    "requested": "the bot is already on its way",
    "joining": "the bot is already joining",
    "awaiting_admission": "the bot is already waiting in the meeting lobby",
    "needs_help": "the bot is stuck and needs manual attention -- check it before retriggering",
    "active": "the bot is already in the meeting, recording",
    "stopping": "the bot is already leaving the meeting",
}


class PromptState(TypedDict):
    meeting: Meeting
    title: str
    meeting_id: str
    meeting_url: str | None
    posted: bool
    thread_ts: str | None


class DispatchState(TypedDict):
    meeting_id: str
    title: str
    meeting_url: str
    channel: str
    thread_ts: str | None
    native_id: str | None
    platform: str | None
    success: bool
    error: str | None
    card_message_ts: str | None
    edit_message_ts: str | None
    requester_id: str | None


class OutcomeState(TypedDict):
    meeting_id: str
    title: str
    channel: str
    thread_ts: str | None
    native_id: str | None
    platform: str | None
    card_message_ts: str | None
    outcome: object
    transcript_saved: bool
    transcript_segments: int | None
    transcript_error: str | None


class MeetingWorkflow:
    """Owns the three graphs plus the poller loop. Construct via `MeetingWorkflow.from_settings()`
    for normal use; the explicit constructor exists for tests that want to inject fakes for
    `client`/`watch_state`/`slack_client`."""

    def __init__(self, settings: Settings, client: VexaClient, watch_state: WatchStateStore, slack_client: WebClient):
        self.settings = settings
        self.client = client
        self.watch_state = watch_state
        self.slack = slack_client
        self.transcripts = TranscriptDownloader(client, settings.transcript_dir)
        self._prompt_graph = self._build_prompt_graph()
        self._dispatch_graph = self._build_dispatch_graph()
        self._outcome_graph = self._build_outcome_graph()

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> "MeetingWorkflow":
        settings = settings or Settings.load(require_slack=True)
        return cls(
            settings=settings,
            client=VexaClient.from_settings(settings),
            watch_state=WatchStateStore(settings.watch_state_path),
            slack_client=WebClient(token=settings.slack_bot_token),
        )

    # -- prompt graph: "starts soon, send Vexa?" -----------------------------------------

    def _build_prompt_node(self, state: PromptState) -> PromptState:
        meeting: Meeting = state["meeting"]
        return {
            **state,
            "title": meeting.display_title(),
            "meeting_id": meeting.id,
            "meeting_url": meeting.constructed_meeting_url,
        }

    def _post_prompt_node(self, state: PromptState) -> PromptState:
        if not state["meeting_url"]:
            print(f"[meeting_workflow] meeting {state['meeting_id']} has no constructed_meeting_url, skipping")
            return {**state, "posted": False}
        kwargs = Cards.prompt_card(self.settings.slack_meeting_channel, state["meeting"], state["meeting_id"], state["meeting_url"])
        resp = self.slack.chat_postMessage(**kwargs)
        # This message's own ts becomes the thread anchor for everything else about this meeting.
        return {**state, "posted": True, "thread_ts": resp.get("ts")}

    def _mark_prompted_node(self, state: PromptState) -> PromptState:
        self.watch_state.mark_prompted(
            state["meeting_id"], thread_ts=state.get("thread_ts"), channel=self.settings.slack_meeting_channel
        )
        return state

    def _build_prompt_graph(self):
        graph = StateGraph(PromptState)
        graph.add_node("build_prompt", self._build_prompt_node)
        graph.add_node("post_prompt", self._post_prompt_node)
        graph.add_node("mark_prompted", self._mark_prompted_node)
        graph.set_entry_point("build_prompt")
        graph.add_edge("build_prompt", "post_prompt")
        graph.add_edge("post_prompt", "mark_prompted")
        graph.add_edge("mark_prompted", END)
        return graph.compile()

    # -- dispatch graph: "yes" clicked -> actually send the bot --------------------------

    def _dispatch_bot_node(self, state: DispatchState) -> DispatchState:
        try:
            result = self.client.dispatch_bot(state["meeting_url"])
        except Exception as exc:  # noqa: BLE001 -- surfaced in the Slack reply, never swallowed
            return {**state, "success": False, "error": str(exc)}

        # POST /bots either claims an existing still-planned record (same id kept) or, when that
        # record is already terminal (a retrigger after a "failed"/"needs_help" meeting), spawns a
        # brand-new one with a NEW id. Always trust whatever id this response reports over the
        # pre-resolved one in state, so the watch tracks the dispatch that's actually running.
        if result.meeting_id is not None and result.meeting_id != state["meeting_id"]:
            print(
                f"[meeting_workflow] dispatch created a new meeting record ({result.meeting_id}) distinct "
                f"from the one resolved before dispatch ({state['meeting_id']}) -- watching the new one"
            )
            return {**state, "meeting_id": result.meeting_id, "success": True, "error": None}
        return {**state, "success": True, "error": None}

    def _reply_dispatch_node(self, state: DispatchState) -> DispatchState:
        kwargs, _status_text = Cards.dispatch_card(
            channel=state["channel"],
            title=state["title"],
            meeting_id=state["meeting_id"],
            native_id=state.get("native_id"),
            platform=state.get("platform"),
            meeting_url=state.get("meeting_url"),
            requester_id=state.get("requester_id"),
            success=state["success"],
            error=state.get("error"),
        )
        # thread_ts only applies to posting a brand-new message -- chat_update (the
        # edit_message_ts path below) edits a message in place and can't move it to a thread.
        if not state.get("edit_message_ts") and state.get("thread_ts"):
            kwargs["thread_ts"] = state["thread_ts"]

        if state.get("edit_message_ts"):
            message_ts = state["edit_message_ts"]
            kwargs["ts"] = message_ts
            self.slack.chat_update(**kwargs)
        else:
            resp = self.slack.chat_postMessage(**kwargs)
            message_ts = resp.get("ts")

        thread_ts = state.get("thread_ts") or message_ts
        return {**state, "thread_ts": thread_ts, "card_message_ts": message_ts if state["success"] else None}

    def _register_watch_node(self, state: DispatchState) -> DispatchState:
        if state["success"]:
            self.watch_state.add_watch(
                state["meeting_id"],
                channel=state["channel"],
                title=state["title"],
                thread_ts=state.get("thread_ts"),
                native_id=state.get("native_id"),
                platform=state.get("platform"),
                card_message_ts=state.get("card_message_ts"),
            )
        return state

    def _build_dispatch_graph(self):
        graph = StateGraph(DispatchState)
        graph.add_node("dispatch_bot", self._dispatch_bot_node)
        graph.add_node("reply", self._reply_dispatch_node)
        graph.add_node("register_watch", self._register_watch_node)
        graph.set_entry_point("dispatch_bot")
        graph.add_edge("dispatch_bot", "reply")
        graph.add_edge("reply", "register_watch")
        graph.add_edge("register_watch", END)
        return graph.compile()

    def dispatch_meeting_request(
        self,
        meeting_id: str,
        title: str,
        meeting_url: str,
        channel: str,
        thread_ts: str | None = None,
        native_id: str | None = None,
        platform: str | None = None,
        edit_message_ts: str | None = None,
        requester_id: str | None = None,
    ) -> DispatchState:
        """Entry point SlackMeetingBot's vexa_join_yes/vexa_retry_dispatch handlers (and
        dispatch_meeting_by_native_id, below) call."""
        return self._dispatch_graph.invoke(
            {
                "meeting_id": meeting_id,
                "title": title,
                "meeting_url": meeting_url,
                "channel": channel,
                "thread_ts": thread_ts,
                "native_id": native_id,
                "platform": platform,
                "edit_message_ts": edit_message_ts,
                "requester_id": requester_id,
                "success": False,
                "error": None,
                "card_message_ts": None,
            }
        )

    def dispatch_meeting_by_native_id(
        self, native_meeting_id: str, channel: str, edit_message_ts: str | None = None, requester_id: str | None = None
    ) -> DispatchState:
        """Entry point for a manual "@bot send vexa <native id>" mention -- same dispatch graph as
        clicking Yes, just looked up fresh by the platform's own meeting id. An unresolvable
        native id, or a meeting past the point a retrigger makes sense, raises ValueError."""
        meeting = self.client.find_meeting_by_native_id(native_meeting_id)
        if meeting is None:
            raise ValueError(f"🚫 No meeting found with native id `{native_meeting_id}`")

        resolved_native_id = meeting.native_meeting_id or native_meeting_id
        if meeting.status in ALREADY_HANDLED_STATUSES:
            raise ValueError(
                f"🚫 Can't retrigger \"{meeting.display_title()}\" (`{resolved_native_id}`) -- "
                f"{ALREADY_HANDLED_STATUSES[meeting.status]} (status={meeting.status})"
            )

        thread = self.watch_state.get_thread(meeting.id)
        thread_ts = thread.get("thread_ts") if thread and thread.get("channel") == channel else None

        return self.dispatch_meeting_request(
            meeting.id,
            meeting.display_title(),
            meeting.constructed_meeting_url or "",
            channel,
            thread_ts=thread_ts,
            native_id=resolved_native_id,
            platform=meeting.platform,
            edit_message_ts=edit_message_ts,
            requester_id=requester_id,
        )

    # -- outcome graph: watched meeting finished -> report --------------------------------

    def _check_outcome_node(self, state: OutcomeState) -> OutcomeState:
        return {**state, "outcome": self.client.check_outcome(state["meeting_id"])}

    def _fetch_transcript_node(self, state: OutcomeState) -> OutcomeState:
        """Best-effort: only attempted once the recording itself is confirmed saved, and never
        allowed to fail the outcome report -- a missing/broken transcript is noted on the card,
        not a reason to withhold the "recording saved" message the user is actually waiting on."""
        outcome = state["outcome"]
        if not (outcome.terminal and outcome.success):
            return {**state, "transcript_saved": False, "transcript_segments": None, "transcript_error": None}

        platform, native_id = state.get("platform"), state.get("native_id")
        if not platform or not native_id:
            return {
                **state,
                "transcript_saved": False,
                "transcript_segments": None,
                "transcript_error": "no platform/native id on this watch -- can't look up a transcript",
            }

        try:
            transcript, _path = self.transcripts.download(platform, native_id)
        except VexaAPIError as exc:
            print(f"[meeting_workflow] transcript fetch failed for {state['meeting_id']} ({platform}/{native_id}): {exc}")
            return {**state, "transcript_saved": False, "transcript_segments": None, "transcript_error": str(exc)}
        except Exception as exc:  # noqa: BLE001 -- one bad transcript must not break outcome reporting
            print(f"[meeting_workflow] unexpected error fetching transcript for {state['meeting_id']}: {exc!r}")
            return {**state, "transcript_saved": False, "transcript_segments": None, "transcript_error": str(exc)}

        return {**state, "transcript_saved": True, "transcript_segments": len(transcript.segments), "transcript_error": None}

    def _report_outcome_node(self, state: OutcomeState) -> OutcomeState:
        outcome = state["outcome"]
        if not outcome.terminal:
            return state
        attachment = Cards.outcome_card(
            title=state["title"],
            native_id=state.get("native_id"),
            outcome=outcome,
            transcript_saved=state.get("transcript_saved", False),
            transcript_segments=state.get("transcript_segments"),
            transcript_error=state.get("transcript_error"),
        )
        print(f"[meeting_workflow] reporting outcome for meeting {state['meeting_id']}: success={outcome.success}")

        card_message_ts = state.get("card_message_ts")
        if card_message_ts:
            # Edit the SAME message the dispatch confirmation posted, in place -- this both shows
            # the final result and drops the Stop-bot button in one call, rather than a separate
            # threaded reply plus a second "clear the button" edit.
            self.slack.chat_update(**Cards.update_card_status_kwargs(state["channel"], card_message_ts, attachment))
        else:
            # No card message to edit (a watch predating this feature, or one registered without
            # a dispatch confirmation ever posting) -- fall back to a fresh message in the thread.
            id_display = Cards.id_display(state.get("native_id"), state["meeting_id"])
            detail = Cards.detail_text(state["title"], id_display)
            kwargs = Cards.new_card_kwargs(state["channel"], detail, attachment)
            if state.get("thread_ts"):
                kwargs["thread_ts"] = state["thread_ts"]
            self.slack.chat_postMessage(**kwargs)
        return state

    def _clear_watch_node(self, state: OutcomeState) -> OutcomeState:
        if state["outcome"].terminal:
            self.watch_state.remove_watch(state["meeting_id"])
        return state

    def _build_outcome_graph(self):
        graph = StateGraph(OutcomeState)
        graph.add_node("check_outcome", self._check_outcome_node)
        graph.add_node("fetch_transcript", self._fetch_transcript_node)
        graph.add_node("report_outcome", self._report_outcome_node)
        graph.add_node("clear_watch", self._clear_watch_node)
        graph.set_entry_point("check_outcome")
        graph.add_edge("check_outcome", "fetch_transcript")
        graph.add_edge("fetch_transcript", "report_outcome")
        graph.add_edge("report_outcome", "clear_watch")
        graph.add_edge("clear_watch", END)
        return graph.compile()

    def _invoke_outcome_graph_for_watch(self, meeting_id: str, watch: dict) -> None:
        self._outcome_graph.invoke(
            {
                "meeting_id": meeting_id,
                "title": watch["title"],
                "channel": watch["channel"],
                "thread_ts": watch.get("thread_ts"),
                "native_id": watch.get("native_id"),
                "platform": watch.get("platform"),
                "card_message_ts": watch.get("card_message_ts"),
                "outcome": None,
                "transcript_saved": False,
                "transcript_segments": None,
                "transcript_error": None,
            }
        )

    def check_and_report_outcome_now(self, meeting_id) -> None:
        """Report one watched meeting's outcome immediately instead of waiting for the next
        poller tick -- entry point for WebhookServer's meeting.completed handler. The webhook is
        deliberately treated as nothing more than a "check this one now" nudge, never as a trusted
        source of the outcome itself -- this reuses the same GET /meetings + GET /recordings
        verification report_outcomes_once() does every tick. A meeting_id with no active watch is
        a silent no-op."""
        watch = self.watch_state.list_watches().get(str(meeting_id))
        if watch is None:
            return
        try:
            self._invoke_outcome_graph_for_watch(str(meeting_id), watch)
        except Exception as exc:  # noqa: BLE001 -- one bad webhook-triggered check must not crash the receiver
            print(f"[meeting_workflow] webhook-triggered outcome check failed for {meeting_id}: {exc!r}")

    # -- poller loop ------------------------------------------------------------------------

    def prompt_upcoming_meetings_once(self) -> None:
        for meeting in self.client.list_scheduled_meetings():
            if not meeting.id or not meeting.scheduled_at:
                continue
            if self.watch_state.is_prompted(meeting.id):
                continue
            try:
                minutes_out = Cards.minutes_until(meeting.scheduled_at)
            except ValueError:
                print(f"[meeting_workflow] could not parse scheduled_at={meeting.scheduled_at!r}, skipping")
                continue
            # Outside [-GRACE_MINUTES, lead_minutes]: too far in the future, or too far past its
            # start to be anything but a stale leftover -- skip either way.
            if minutes_out > self.settings.meeting_prompt_lead_minutes or minutes_out < -GRACE_MINUTES:
                continue
            print(f"[meeting_workflow] prompting for meeting {meeting.id}, {minutes_out:.1f}m out")
            self._prompt_graph.invoke({"meeting": meeting, "title": "", "meeting_id": "", "meeting_url": None, "posted": False, "thread_ts": None})

    def report_outcomes_once(self) -> None:
        for meeting_id, watch in self.watch_state.list_watches().items():
            try:
                self._invoke_outcome_graph_for_watch(meeting_id, watch)
            except Exception as exc:  # noqa: BLE001 -- one bad lookup must not drop the watch
                print(f"[meeting_workflow] could not check outcome for {meeting_id}: {exc!r}")

    @staticmethod
    def _minutes_since(iso_ts: str) -> float:
        ts = iso_ts.replace("Z", "+00:00")
        then = datetime.fromisoformat(ts)
        if then.tzinfo is None:
            then = then.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - then).total_seconds() / 60

    def report_and_stop_stuck_admissions_once(self) -> None:
        """For every watched meeting still stuck in PRE_ACTIVE_STATUSES after
        stuck_admission_timeout_minutes, force-stop the bot and report failure. This project's own
        safety net, not a confirmed Vexa-side timeout for a lobby wait."""
        for meeting_id, watch in self.watch_state.list_watches().items():
            dispatched_at = watch.get("dispatched_at")
            if not dispatched_at:
                continue  # watch predates this feature -- nothing to compare against

            try:
                elapsed = self._minutes_since(dispatched_at)
            except ValueError:
                continue
            if elapsed < self.settings.stuck_admission_timeout_minutes:
                continue

            try:
                meeting = self.client.get_meeting(meeting_id)
            except Exception as exc:  # noqa: BLE001 -- one bad lookup must not drop the watch
                print(f"[meeting_workflow] could not check {meeting_id} for stuck admission: {exc!r}")
                continue

            if meeting.status not in PRE_ACTIVE_STATUSES:
                continue  # got in (or already finished) since dispatch -- not this check's concern

            title = watch.get("title") or meeting.display_title()
            native_id = meeting.native_meeting_id
            if meeting.platform and native_id:
                try:
                    self.client.stop_bot(meeting.platform, native_id)
                except Exception as exc:  # noqa: BLE001 -- best-effort; still report + stop watching
                    print(f"[meeting_workflow] could not force-stop stuck bot for {meeting_id}: {exc!r}")
            else:
                print(f"[meeting_workflow] {meeting_id} has no platform/native_meeting_id, can't force-stop it")

            print(f"[meeting_workflow] bot never joined for {meeting_id} ({title!r}), gave up after {elapsed:.0f}m")
            attachment = Cards.stuck_admission_card(title=title, native_id=native_id, elapsed_minutes=elapsed, status=meeting.status)

            card_message_ts = watch.get("card_message_ts")
            if card_message_ts:
                self.slack.chat_update(**Cards.update_card_status_kwargs(watch["channel"], card_message_ts, attachment))
            else:
                id_display = Cards.id_display(native_id, meeting_id)
                detail = Cards.detail_text(title, id_display)
                kwargs = Cards.new_card_kwargs(watch["channel"], detail, attachment)
                if watch.get("thread_ts"):
                    kwargs["thread_ts"] = watch["thread_ts"]
                self.slack.chat_postMessage(**kwargs)
            self.watch_state.remove_watch(meeting_id)

    def report_and_resolve_stuck_stopping_once(self) -> None:
        """Safety net for a bot stuck in Vexa's "stopping" status that never reaches
        "completed"/"failed" on its own -- observed live when a host removes the bot directly
        from the Teams meeting UI instead of using the Stop-bot button: Vexa's own status can sit
        at "stopping" indefinitely until a SECOND DELETE /bots call is issued. This automates that
        second call: after stuck_admission_timeout_minutes stuck in "stopping", re-issues
        stop_bot() once as a nudge; if it's still stuck one poller tick later, gives up and
        reports it instead of leaving the watch (and the planner UI's "Bot is leaving the
        meeting" label) stuck silently forever."""
        for meeting_id, watch in self.watch_state.list_watches().items():
            try:
                meeting = self.client.get_meeting(meeting_id)
            except Exception as exc:  # noqa: BLE001 -- one bad lookup must not drop the watch
                print(f"[meeting_workflow] could not check {meeting_id} for stuck stopping: {exc!r}")
                continue
            if meeting.status != "stopping":
                continue

            entered_stopping_at = meeting.time_entered_status("stopping")
            if not entered_stopping_at:
                continue
            try:
                elapsed = self._minutes_since(entered_stopping_at)
            except ValueError:
                continue
            if elapsed < self.settings.stuck_admission_timeout_minutes:
                continue

            if not watch.get("stopping_nudge_sent"):
                if meeting.platform and meeting.native_meeting_id:
                    try:
                        self.client.stop_bot(meeting.platform, meeting.native_meeting_id)
                        print(f"[meeting_workflow] {meeting_id} stuck in 'stopping' for {elapsed:.0f}m -- re-issued stop_bot as a nudge")
                    except Exception as exc:  # noqa: BLE001 -- best-effort nudge
                        print(f"[meeting_workflow] nudge stop_bot failed for {meeting_id}: {exc!r}")
                else:
                    print(f"[meeting_workflow] {meeting_id} has no platform/native_meeting_id, can't nudge stop_bot")
                self.watch_state.mark_stopping_nudge_sent(meeting_id)
                continue  # give the nudge one more poller tick to take effect before giving up

            title = watch.get("title") or meeting.display_title()
            native_id = meeting.native_meeting_id
            print(f"[meeting_workflow] {meeting_id} ({title!r}) still stuck in 'stopping' after a nudge, giving up after {elapsed:.0f}m")
            attachment = Cards.stuck_stopping_card(title=title, native_id=native_id, elapsed_minutes=elapsed)

            card_message_ts = watch.get("card_message_ts")
            if card_message_ts:
                self.slack.chat_update(**Cards.update_card_status_kwargs(watch["channel"], card_message_ts, attachment))
            else:
                id_display = Cards.id_display(native_id, meeting_id)
                detail = Cards.detail_text(title, id_display)
                kwargs = Cards.new_card_kwargs(watch["channel"], detail, attachment)
                if watch.get("thread_ts"):
                    kwargs["thread_ts"] = watch["thread_ts"]
                self.slack.chat_postMessage(**kwargs)
            self.watch_state.remove_watch(meeting_id)

    def cleanup_stale_meetings_once(self) -> None:
        """Cancel any "scheduled" meeting whose start passed more than stale_meeting_cleanup_hours
        ago -- these are never going to get prompted and would otherwise sit in Vexa's meetings
        table forever. delete_meeting() only succeeds while status is still "scheduled"/"idle", so
        this can never touch a meeting a bot is actually on."""
        threshold_minutes = self.settings.stale_meeting_cleanup_hours * 60
        for meeting in self.client.list_scheduled_meetings():
            if not meeting.id or not meeting.scheduled_at:
                continue
            try:
                minutes_out = Cards.minutes_until(meeting.scheduled_at)
            except ValueError:
                continue
            if minutes_out >= -threshold_minutes:
                continue
            try:
                self.client.delete_meeting(meeting.id)
                print(
                    f"[meeting_workflow] cancelled stale meeting {meeting.id} ({meeting.display_title()!r}), "
                    f"{-minutes_out / 60:.1f}h past its scheduled start"
                )
            except Exception as exc:  # noqa: BLE001 -- one bad delete must not stop the sweep
                print(f"[meeting_workflow] could not cancel stale meeting {meeting.id}: {exc!r}")

    def run_forever(self) -> None:
        print(
            f"[meeting_workflow] starting -- interval={self.settings.meeting_prompt_interval_seconds}s, "
            f"lead={self.settings.meeting_prompt_lead_minutes}m, "
            f"stuck-admission-timeout={self.settings.stuck_admission_timeout_minutes}m, "
            f"stale-cleanup={self.settings.stale_meeting_cleanup_hours}h, "
            f"channel={self.settings.slack_meeting_channel}, Ctrl+C to stop"
        )
        while True:
            try:
                self.prompt_upcoming_meetings_once()
                self.report_outcomes_once()
                self.report_and_stop_stuck_admissions_once()
                self.report_and_resolve_stuck_stopping_once()
                self.cleanup_stale_meetings_once()
            except Exception as exc:  # noqa: BLE001 -- one bad tick must not kill the loop
                print(f"[meeting_workflow] tick FAILED (will retry next interval): {exc!r}")
            time.sleep(self.settings.meeting_prompt_interval_seconds)


def main() -> None:
    MeetingWorkflow.from_settings().run_forever()


if __name__ == "__main__":
    main()

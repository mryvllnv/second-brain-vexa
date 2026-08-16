"""
SlackMeetingBot -- Socket Mode entry point for the Vexa meeting-reminder workflow. Handles the
two buttons MeetingWorkflow's prompt graph posts (vexa_join_yes / vexa_join_no), the Stop-bot and
Retry buttons dispatch/outcome cards carry, plus one app_mention command to (re)trigger dispatch
by meeting id -- e.g. "@Bot send vexa 12" -- since answering "No", or letting a prompt's buttons
go stale, otherwise left no way to send Vexa to a meeting short of replanning it from scratch.

Also wires up PlannerCommands (see planner_commands.py), which adds the `/vexa-plan`, `/vexa-queue`,
and `/vexa-cleanup` slash commands -- the Slack-native replacement for the planner UI's
plan-a-meeting form, meeting queue table, and "Clean up everything" button.

The app_mention command needs "Event Subscriptions" turned on for this Slack app (separate toggle
from the "Interactivity & Shortcuts" the buttons need) with the "app_mentions:read" bot scope
subscribed to the "app_mention" event -- still no Request URL needed, Socket Mode delivers events
the same way it delivers button clicks. `/vexa-plan`, `/vexa-queue`, and `/vexa-cleanup` need to be
added under "Slash Commands" in the Slack app config -- also no Request URL needed over Socket Mode.

Run it:

    python -m vexa_poc.slack.bot
"""

from __future__ import annotations

import os
import re
import sys
import threading

import certifi

os.environ.setdefault("SSL_CERT_FILE", certifi.where())

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

from ..vexa.api_client import VexaClient
from ..workflow.meeting_workflow import MeetingWorkflow
from ..core.settings import Settings
from .cards import MeetingCardFormatter as Cards
from .planner_commands import PlannerCommands
from ..core.watch_state import WatchStateStore

# Deliberately not \d+ -- native meeting ids are all-digits on Teams/Zoom but can be
# alphanumeric-with-hyphens on Google Meet, so this matches the token after "send vexa"
# (optionally "to"/"meeting" filler words) rather than assuming a digit-only id.
_NATIVE_ID_RE = re.compile(r"send\s+vexa\s+(?:to\s+)?(?:meeting\s+)?([\w-]+)", re.IGNORECASE)


class SlackMeetingBot:
    def __init__(self, settings: Settings, workflow: MeetingWorkflow, client: VexaClient, watch_state: WatchStateStore):
        self.settings = settings
        self.workflow = workflow
        self.client = client
        self.watch_state = watch_state
        self.app = App(token=settings.slack_bot_token)
        self._register_handlers()
        # Slack-native replacement for the planner UI's plan form + queue table (rollout step 1
        # of docs/slack-planner-integration-plan.md) -- registers its own commands/actions onto
        # this same app, kept in its own class so it doesn't touch anything above this line.
        self.planner_commands = PlannerCommands(self.app, self.client, self.watch_state, self.settings)

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> "SlackMeetingBot":
        settings = settings or Settings.load(require_slack=True)
        workflow = MeetingWorkflow.from_settings(settings)
        return cls(settings, workflow, workflow.client, workflow.watch_state)

    def _register_handlers(self) -> None:
        self.app.action("vexa_join_yes")(self._on_join_yes)
        self.app.action("vexa_join_no")(self._on_join_no)
        self.app.action("vexa_stop_bot")(self._on_stop_bot)
        self.app.action("vexa_retry_dispatch")(self._on_retry_dispatch)
        self.app.event("app_mention")(self._on_app_mention)

    def start(self) -> None:
        handler = SocketModeHandler(self.app, self.settings.slack_app_token)
        print("[slack] connecting via Socket Mode -- waiting for meeting-reminder button clicks")
        handler.start()

    # -- "Yes, send Vexa" -----------------------------------------------------------------

    def _dispatch_in_background(
        self, client, channel: str, message_ts: str, meeting_id: str, title: str, meeting_url: str,
        native_id: str | None = None, platform: str | None = None, user_id: str | None = None,
    ) -> None:
        """Runs off the action-handler thread so ack() happens inside Slack's short window
        instead of blocking on the Vexa dispatch call. edit_message_ts=message_ts means the
        dispatch graph folds the result directly into the SAME message the Yes button was on."""
        try:
            self.workflow.dispatch_meeting_request(
                meeting_id, title, meeting_url, channel,
                thread_ts=message_ts, native_id=native_id, platform=platform,
                edit_message_ts=message_ts, requester_id=user_id,
            )
        except Exception as exc:  # noqa: BLE001 -- must not leave the button click unanswered
            print(f"[slack] dispatch_meeting_request crashed for meeting {meeting_id}: {exc!r}", file=sys.stderr)
            attachment = Cards.attachment(f"❌ Failed to send Vexa to \"{title}\": {exc}", "danger")
            client.chat_update(**Cards.update_card_status_kwargs(channel, message_ts, attachment))
        # On success or a clean (non-crashing) failure, the dispatch graph's own reply node
        # already edited message_ts with the real result -- nothing further to do here.

    def _on_join_yes(self, ack, body: dict, action: dict, client, logger) -> None:
        """`value` is "meeting_id|native_id|platform|title|meeting_url" -- packed into one string
        since Slack button values are plain strings, not structured data."""
        ack()
        channel = body["channel"]["id"]
        message_ts = body["message"]["ts"]
        user_id = body.get("user", {}).get("id")
        meeting_id, native_id, platform, title, meeting_url = action["value"].split("|", 4)
        logger.info("vexa_join_yes clicked: meeting_id=%s title=%r channel=%s user=%s", meeting_id, title, channel, user_id)
        # Instant feedback in the attachment card only -- the top-level frozen detail text is
        # deliberately left untouched. Also drops the Yes/No buttons immediately, closing the
        # window for a double-click to fire two dispatches.
        who = f" by <@{user_id}>" if user_id else ""
        try:
            attachment = Cards.attachment(f"✅ \"{title}\" confirmed{who} — sending Vexa now...", None)
            client.chat_update(**Cards.update_card_status_kwargs(channel, message_ts, attachment))
        except Exception as exc:  # noqa: BLE001 -- a cosmetic edit failing must not block the dispatch
            print(f"[slack] could not post interim confirm state: {exc!r}", file=sys.stderr)
        threading.Thread(
            target=self._dispatch_in_background,
            args=(client, channel, message_ts, meeting_id, title, meeting_url, native_id or None, platform or None, user_id),
            daemon=True,
        ).start()

    # -- "No" -------------------------------------------------------------------------------

    def _on_join_no(self, ack, body: dict, action: dict, client, logger) -> None:
        """No dispatch -- records the decline (so the planner UI's queue can tell "still awaiting
        response" apart from "already said no") and replaces the card's status with a plain
        acknowledgement plus a Retry button, since declining is often a misclick/"not yet" rather
        than a real "never"."""
        ack()
        channel = body["channel"]["id"]
        message_ts = body["message"]["ts"]
        user_id = body.get("user", {}).get("id")
        meeting_id, native_id, title = action["value"].split("|", 2)
        logger.info("vexa_join_no clicked: meeting_id=%s title=%r channel=%s user=%s", meeting_id, title, channel, user_id)
        self.watch_state.mark_declined(meeting_id)
        who = f" by <@{user_id}>" if user_id else ""
        text = f"🚫 Declined{who}."
        retry_element = Cards.retry_action_element(native_id or None)
        attachment = Cards.attachment(text, "warning", [retry_element] if retry_element else None)
        client.chat_update(**Cards.update_card_status_kwargs(channel, message_ts, attachment))

    # -- "Stop bot" -----------------------------------------------------------------------

    def _stop_bot_in_background(
        self, client, channel: str, message_ts: str, meeting_id: str, platform: str, native_id: str,
        title: str, user_id: str | None = None,
    ) -> None:
        """Checks the meeting's current status before calling stop_bot() rather than firing
        blind: this button lives on a message that can still be clicked long after the meeting
        already finished naturally, so a stale click should say "already finished" rather than
        call DELETE /bots/... against a meeting that's no longer running anything."""

        def update_card(text: str, color: str | None) -> None:
            attachment = Cards.attachment(text, color)
            client.chat_update(**Cards.update_card_status_kwargs(channel, message_ts, attachment))

        try:
            meeting = self.client.get_meeting(meeting_id)
        except Exception as exc:  # noqa: BLE001 -- must not leave the button click unanswered
            update_card(f"⚠️ Could not check status of \"{title}\" (`{native_id}`) before stopping: {exc}", "danger")
            return

        if meeting.status in ("completed", "failed"):
            update_card(f"ℹ️ Nothing to stop -- \"{title}\" (`{native_id}`) already finished (status={meeting.status}).", None)
            return

        try:
            self.client.stop_bot(platform, native_id)
        except Exception as exc:  # noqa: BLE001
            update_card(f"⚠️ Could not stop the bot for \"{title}\" (`{native_id}`): {exc}", "danger")
            return

        # Deliberately KEEP the watch registered -- DELETE /bots just tells the bot to leave, it
        # doesn't mean Vexa has finished flushing/uploading the recording yet. MeetingWorkflow's
        # normal outcome poller (using this same card_message_ts, already in the watch) will
        # replace this interim card with the confirmed Recording saved/failed + transcript result
        # once that's done -- and report_and_resolve_stuck_stopping_once() covers the case where
        # Vexa's own status never actually leaves "stopping" on its own.
        who = f" by <@{user_id}>" if user_id else ""
        started_at, _ended_at = meeting.recording_timing()
        attachment = Cards.stop_card(title=title, who=who, started_at=started_at)
        client.chat_update(**Cards.update_card_status_kwargs(channel, message_ts, attachment))

    def _on_stop_bot(self, ack, body: dict, action: dict, client, logger) -> None:
        """`value` is "meeting_id|platform|native_id|title" -- the Stop-bot button attached to the
        dispatch confirmation."""
        ack()
        channel = body["channel"]["id"]
        message_ts = body["message"]["ts"]
        user_id = body.get("user", {}).get("id")
        meeting_id, platform, native_id, title = action["value"].split("|", 3)
        logger.info(
            "vexa_stop_bot clicked: meeting_id=%s platform=%s native_id=%s channel=%s user=%s",
            meeting_id, platform, native_id, channel, user_id,
        )
        try:
            attachment = Cards.attachment("🛑 Stopping the bot...", None)
            client.chat_update(**Cards.update_card_status_kwargs(channel, message_ts, attachment))
        except Exception as exc:  # noqa: BLE001 -- a cosmetic edit failing must not block the stop
            print(f"[slack] could not post interim stopping state: {exc!r}", file=sys.stderr)
        threading.Thread(
            target=self._stop_bot_in_background,
            args=(client, channel, message_ts, meeting_id, platform, native_id, title, user_id),
            daemon=True,
        ).start()

    # -- "@Bot send vexa <native id>" + Retry ------------------------------------------------

    def _report_mention_failure(self, client, channel: str, edit_message_ts: str | None, native_id: str, text: str) -> None:
        """When there's an existing card to fold this into (the Retry-button path), updates its
        attachment in place with a Retry button of its own -- the card's frozen detail line is
        left untouched. The plain @mention path (no edit_message_ts) just posts a fresh message."""
        retry_element = Cards.retry_action_element(native_id)
        if edit_message_ts:
            attachment = Cards.attachment(text, "danger", [retry_element] if retry_element else None)
            client.chat_update(**Cards.update_card_status_kwargs(channel, edit_message_ts, attachment))
        else:
            client.chat_postMessage(channel=channel, text=text)

    def _mention_dispatch_in_background(
        self, client, channel: str, native_id: str, edit_message_ts: str | None = None, requester_id: str | None = None
    ) -> None:
        try:
            self.workflow.dispatch_meeting_by_native_id(native_id, channel, edit_message_ts=edit_message_ts, requester_id=requester_id)
        except ValueError as exc:
            # Expected, user-facing cases: unknown native id, or a meeting past the point a
            # retrigger makes sense -- the message is already written for a human.
            self._report_mention_failure(client, channel, edit_message_ts, native_id, str(exc))
        except Exception as exc:  # noqa: BLE001 -- anything unexpected must not vanish silently
            print(f"[slack] dispatch_meeting_by_native_id crashed for native id {native_id}: {exc!r}", file=sys.stderr)
            self._report_mention_failure(client, channel, edit_message_ts, native_id, f"⚠️ Could not send Vexa to meeting `{native_id}`: {exc}")
        # On success or a clean (non-crashing) failure, the dispatch graph's own reply node
        # already posts/edits the outcome -- nothing further to say here.

    def _on_retry_dispatch(self, ack, body: dict, action: dict, client, logger) -> None:
        """`value` is just the native id. Drops the Retry button immediately, before the dispatch
        even starts, by explicitly replacing the card's attachment with a button-less one -- this
        also leaves the card's frozen detail line completely untouched, only the status changes."""
        ack()
        channel = body["channel"]["id"]
        message_ts = body["message"]["ts"]
        user_id = body.get("user", {}).get("id")
        native_id = action["value"]
        logger.info("vexa_retry_dispatch clicked: native_id=%s channel=%s user=%s", native_id, channel, user_id)
        who = f" by <@{user_id}>" if user_id else ""
        try:
            attachment = Cards.attachment(f"🔁 Retrying{who}...", None)
            client.chat_update(**Cards.update_card_status_kwargs(channel, message_ts, attachment))
        except Exception as exc:  # noqa: BLE001 -- a cosmetic edit failing must not block the retry
            print(f"[slack] could not clear Retry button: {exc!r}", file=sys.stderr)
        threading.Thread(
            target=self._mention_dispatch_in_background,
            args=(client, channel, native_id, message_ts, user_id),
            daemon=True,
        ).start()

    def _on_app_mention(self, event: dict, client, logger) -> None:
        """"@Bot send vexa <native meeting id>" -- the retrigger path for a meeting you answered
        "No" to, or whose prompt buttons went stale."""
        text = event.get("text", "")
        channel = event["channel"]
        logger.info("app_mention raw text=%r", text)
        match = _NATIVE_ID_RE.search(text)
        if not match:
            client.chat_postMessage(
                channel=channel,
                text=(
                    "💬 Mention me with a meeting's native id to (re)send Vexa, e.g. "
                    "`@Bot send vexa 332203240846948` -- that's the id shown in the planner UI's "
                    "meeting queue / recordings table."
                ),
            )
            return
        native_id = match.group(1)
        requester_id = event.get("user")
        logger.info("app_mention: dispatch requested for native_id=%s channel=%s user=%s", native_id, channel, requester_id)
        threading.Thread(
            target=self._mention_dispatch_in_background,
            args=(client, channel, native_id, None, requester_id),
            daemon=True,
        ).start()


def main() -> None:
    SlackMeetingBot.from_settings().start()


if __name__ == "__main__":
    main()

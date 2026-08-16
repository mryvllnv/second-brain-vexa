"""
PlannerCommands -- Slack-native replacement for the planner UI's plan-a-meeting form and meeting
queue table. This is step 1 of docs/slack-planner-integration-plan.md's rollout plan:
`/vexa-plan` (opens a modal, replaces the form) and `/vexa-queue` (posts the current queue with
per-meeting "View log"/"Cancel" buttons, replaces the queue table). Recordings/transcripts
delivery and `/vexa-cleanup` are later steps, not built here.

Kept in its own class, registered onto the same Bolt App SlackMeetingBot already owns, so the
existing prompt/dispatch/outcome/stop-bot handlers in bot.py are completely untouched -- this only
adds the two new slash commands and their own view/action handlers.

Access control: anyone in the channel can plan, view the queue, or cancel a planned meeting --
same as the planner UI today (it has no auth layer either). See "Open questions" in
docs/slack-planner-integration-plan.md if that ever needs tightening.

Both new slash commands need to be added under "Slash Commands" in the Slack app config -- Socket
Mode delivers them the same way it delivers button clicks and app_mention, so (like those) no
Request URL is needed, just the command name + a short description.
"""

from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timezone

from ..core.cleanup import run_cleanup
from ..core.exceptions import VexaAPIError
from ..core.models import PLATFORM_LABELS, Meeting
from ..core.settings import Settings
from ..core.watch_state import WatchStateStore
from ..vexa.api_client import VexaClient
from .cards import MeetingCardFormatter as Cards

# Mirrors planner_ui.py's STATUS_LABELS (text-only here -- no CSS badge needed in Slack). Kept as
# its own copy rather than importing from planner_ui.py: that module is a whole HTTP server this
# class has no other reason to depend on, and the two dicts are small enough that duplication is
# cheaper than the coupling.
QUEUE_STATUS_LABELS = {
    "idle": "Not scheduled yet",
    "scheduled": "Waiting for start time",
    "requested": "Dispatch requested — bot starting up",
    "joining": "Bot joining the meeting",
    "awaiting_admission": "Bot is in the lobby, waiting to be admitted",
    "needs_help": "Bot needs help — check manually",
    "active": "Bot is in the meeting, recording",
    "stopping": "Bot is leaving the meeting",
    "completed": "Finished — recording ready",
    "failed": "Failed",
}
QUEUE_STATUSES_TO_SHOW = set(QUEUE_STATUS_LABELS)
CANCELABLE_STATUSES = {"scheduled", "idle"}
MAX_QUEUE_ROWS = 10  # keeps the response comfortably under Slack's 50-block-per-message limit

# A quick-scan visual signal in place of the planner UI's colored badges -- there's no per-row
# color available inside one Slack message the way an attachment's `color` gives a whole card one.
STATUS_EMOJI = {
    "idle": "⚪",
    "scheduled": "🕒",
    "requested": "🚀",
    "joining": "🚪",
    "awaiting_admission": "🚪",
    "needs_help": "⚠️",
    "active": "🔴",
    "stopping": "🚪",
    "completed": "✅",
    "failed": "❌",
}


def _friendly_status(meeting: Meeting) -> str:
    # User-facing (unlike planner_ui.py's dev-facing log, which shows Vexa's raw status-slug
    # values verbatim on purpose). Only ever shows ONE de-slugged reason, not
    # failure_stage-plus-completion_reason concatenated -- "Failed — awaiting admission rejected"
    # reads like a sentence; "Failed at awaiting_admission / awaiting_admission_rejected" reads
    # like a stack trace. completion_reason is preferred since it's usually the more specific of
    # the two; falls back to failure_stage only if Vexa didn't report one.
    label = QUEUE_STATUS_LABELS.get(meeting.status or "", meeting.status or "unknown")
    if meeting.status == "completed" and meeting.completion_reason:
        label = f"{label} ({Cards.friendly_stop_reason(meeting.completion_reason)})"
    elif meeting.status == "failed":
        reason = Cards.friendly_stop_reason(meeting.completion_reason) or Cards.friendly_stop_reason(meeting.failure_stage)
        if reason:
            label = f"Failed — {reason}"
    return label


def _title_only(meeting: Meeting) -> str:
    """Same fallback wording as Meeting.display_title() (a real title, or "{Platform} meeting"),
    but WITHOUT that method's own embedded native-id backticks -- _meeting_line always appends the
    native id itself, right next to the title, the same way for every row (titled or not)."""
    if meeting.title:
        return meeting.title
    label = PLATFORM_LABELS.get(meeting.platform or "") or ((meeting.platform or "").title() or None)
    return f"{label} meeting" if label else "Meeting"


def _meeting_line(meeting: Meeting) -> str:
    emoji = STATUS_EMOJI.get(meeting.status or "", "▫️")
    header = f"{emoji} *{_title_only(meeting)}*"
    if meeting.native_meeting_id:
        header += f"  `{meeting.native_meeting_id}`"

    bits = []
    scheduled_display = Cards.format_ts(meeting.scheduled_at)
    if scheduled_display:
        bits.append(f"Scheduled: {scheduled_display}")
    data = meeting.raw.get("data") or {}
    transcribe_enabled = data.get("transcribe_enabled")
    if transcribe_enabled is not None:
        bits.append("Transcription: on" if transcribe_enabled else "Transcription: off")
    meta = "  ·  ".join(bits)
    lines = [header, _friendly_status(meeting)]
    if meta:
        lines.append(meta)
    return "\n".join(lines)


def _format_transition(t: dict) -> str:
    ts = t.get("timestamp") or ""
    ts_short = ts.replace("T", " ").split(".")[0] if ts else "?"
    frm = t.get("from") or "start"
    to = t.get("to", "?")
    line = f"{ts_short} UTC   {frm} -> {to}"
    reason = t.get("reason")
    if reason:
        line += f"\n              {reason}"
    return line


class PlannerCommands:
    def __init__(self, app, client: VexaClient, watch_state: WatchStateStore, settings: Settings):
        self.app = app
        self.client = client
        self.watch_state = watch_state
        self.settings = settings
        self._register_handlers()

    def _register_handlers(self) -> None:
        self.app.command("/vexa-plan")(self._on_vexa_plan)
        self.app.view("vexa_plan_submit")(self._on_plan_submit)
        self.app.command("/vexa-queue")(self._on_vexa_queue)
        self.app.action("vexa_view_log")(self._on_view_log)
        self.app.action("vexa_cancel_meeting")(self._on_cancel_meeting)
        self.app.command("/vexa-cleanup")(self._on_vexa_cleanup)
        self.app.action("vexa_confirm_cleanup")(self._on_confirm_cleanup)

    # -- /vexa-plan -------------------------------------------------------------------------

    @staticmethod
    def _plan_modal_view(channel_id: str | None, user_id: str | None) -> dict:
        return {
            "type": "modal",
            "callback_id": "vexa_plan_submit",
            "private_metadata": json.dumps({"channel_id": channel_id, "user_id": user_id}),
            "title": {"type": "plain_text", "text": "Plan a meeting"},
            "submit": {"type": "plain_text", "text": "Plan meeting"},
            "close": {"type": "plain_text", "text": "Cancel"},
            "blocks": [
                {
                    "type": "input",
                    "block_id": "meeting_url_block",
                    "label": {"type": "plain_text", "text": "Meeting link"},
                    "element": {
                        "type": "plain_text_input",
                        "action_id": "meeting_url",
                        "placeholder": {"type": "plain_text", "text": "https://teams.microsoft.com/meet/..."},
                    },
                },
                {
                    "type": "input",
                    "block_id": "when_block",
                    "label": {"type": "plain_text", "text": "Date & time"},
                    "element": {"type": "datetimepicker", "action_id": "when"},
                },
                {
                    "type": "input",
                    "block_id": "title_block",
                    "optional": True,
                    "label": {"type": "plain_text", "text": "Title"},
                    "element": {
                        "type": "plain_text_input",
                        "action_id": "title",
                        "placeholder": {"type": "plain_text", "text": "Standup"},
                    },
                },
                {
                    "type": "input",
                    "block_id": "silence_block",
                    "optional": True,
                    "label": {"type": "plain_text", "text": "Leave after N minutes of silence"},
                    "element": {
                        "type": "plain_text_input",
                        "action_id": "silence_minutes",
                        "placeholder": {"type": "plain_text", "text": "10 (default) — try 1 for faster testing"},
                    },
                },
            ],
        }

    def _on_vexa_plan(self, ack, body: dict, client, logger) -> None:
        ack()
        view = self._plan_modal_view(body.get("channel_id"), body.get("user_id"))
        client.views_open(trigger_id=body["trigger_id"], view=view)

    def _plan_in_background(self, client, meeting_url: str, scheduled_at: str, title: str | None, silence_value: float | None, channel_id: str | None, user_id: str | None) -> None:
        try:
            meeting = self.client.plan_meeting(meeting_url, scheduled_at, title=title, leave_after_silence_minutes=silence_value)
        except VexaAPIError as exc:
            text = f":warning: Could not plan the meeting: {exc}"
        except Exception as exc:  # noqa: BLE001 -- must still notify the user, not vanish silently
            print(f"[slack] plan_meeting crashed: {exc!r}", file=sys.stderr)
            text = f":warning: Could not plan the meeting: {exc}"
        else:
            when_display = scheduled_at.replace("T", " ").replace("Z", " UTC")
            text = (
                f":white_check_mark: Planned \"{meeting.display_title()}\" for {when_display}. "
                "No auto-join -- the Slack workflow will prompt to send Vexa closer to start time."
            )
        if channel_id and user_id:
            try:
                client.chat_postEphemeral(channel=channel_id, user=user_id, text=text)
            except Exception as exc:  # noqa: BLE001 -- cosmetic notification, must not raise into the thread
                print(f"[slack] could not post plan-meeting confirmation: {exc!r}", file=sys.stderr)

    def _on_plan_submit(self, ack, body: dict, client, view: dict, logger) -> None:
        values = view["state"]["values"]
        meeting_url = (values["meeting_url_block"]["meeting_url"].get("value") or "").strip()
        when_ts = values["when_block"]["when"].get("selected_date_time")
        title = (values.get("title_block", {}).get("title", {}).get("value") or "").strip()
        silence_raw = (values.get("silence_block", {}).get("silence_minutes", {}).get("value") or "").strip()

        errors: dict[str, str] = {}
        if not meeting_url:
            errors["meeting_url_block"] = "A meeting link is required."
        if not when_ts:
            errors["when_block"] = "Pick a date and time."
        silence_value: float | None = None
        if silence_raw:
            try:
                silence_value = float(silence_raw)
            except ValueError:
                errors["silence_block"] = "Must be a number."
        if errors:
            ack(response_action="errors", errors=errors)
            return
        ack()

        scheduled_at = datetime.fromtimestamp(int(when_ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        metadata = json.loads(view.get("private_metadata") or "{}")
        logger.info("vexa_plan_submit: meeting_url=%s scheduled_at=%s title=%r", meeting_url, scheduled_at, title)
        threading.Thread(
            target=self._plan_in_background,
            args=(client, meeting_url, scheduled_at, title or None, silence_value, metadata.get("channel_id"), metadata.get("user_id")),
            daemon=True,
        ).start()

    # -- /vexa-queue ------------------------------------------------------------------------

    def _build_queue_blocks(self, filter_text: str | None) -> list[dict]:
        try:
            meetings = self.client.list_meetings()
        except VexaAPIError as exc:
            return [{"type": "section", "text": {"type": "mrkdwn", "text": f":warning: Could not load meetings: {exc}"}}]

        cleared = self.watch_state.cleared_meeting_ids()
        rows = [m for m in meetings if m.status in QUEUE_STATUSES_TO_SHOW and str(m.id) not in cleared]
        needle = (filter_text or "").strip().lower()
        if needle:
            rows = [m for m in rows if needle in f"{m.display_title()} {m.native_meeting_id or ''}".lower()]
        rows.sort(key=lambda m: m.updated_at or "", reverse=True)
        rows = rows[:MAX_QUEUE_ROWS]

        if not rows:
            empty_text = "(no meetings match that filter)" if needle else "(no meetings yet — plan one with `/vexa-plan`)"
            return [{"type": "section", "text": {"type": "mrkdwn", "text": empty_text}}]

        header = "*Meeting queue*" + (f"  (filter: `{filter_text}`)" if filter_text else "")
        blocks: list[dict] = [{"type": "section", "text": {"type": "mrkdwn", "text": header}}, {"type": "divider"}]
        for meeting in rows:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": _meeting_line(meeting)}})
            buttons = [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "View log"},
                    "action_id": "vexa_view_log",
                    "value": str(meeting.id),
                }
            ]
            if meeting.id and meeting.status in CANCELABLE_STATUSES:
                buttons.append(
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Cancel"},
                        "style": "danger",
                        "action_id": "vexa_cancel_meeting",
                        "value": f"{meeting.id}|{filter_text or ''}",
                        "confirm": {
                            "title": {"type": "plain_text", "text": "Cancel this meeting?"},
                            "text": {
                                "type": "plain_text",
                                "text": f"This cancels the planned meeting \"{meeting.display_title()}\". This cannot be undone.",
                            },
                            "confirm": {"type": "plain_text", "text": "Cancel meeting"},
                            "deny": {"type": "plain_text", "text": "Nevermind"},
                        },
                    }
                )
            blocks.append({"type": "actions", "elements": buttons})
            blocks.append({"type": "divider"})
        return blocks[:-1]  # drop the trailing divider

    def _on_vexa_queue(self, ack, command: dict, respond, logger) -> None:
        ack()
        filter_text = (command.get("text") or "").strip()
        blocks = self._build_queue_blocks(filter_text)
        respond(response_type="in_channel", blocks=blocks, text="Meeting queue")

    def _on_view_log(self, ack, body: dict, action: dict, client, logger) -> None:
        ack()
        meeting_id = action["value"]
        try:
            meeting = self.client.get_meeting(meeting_id)
        except VexaAPIError as exc:
            title = f"Meeting {meeting_id}"
            log_text = f"Could not load activity log: {exc}"
        else:
            title = meeting.display_title()
            lines = [_format_transition(t) for t in meeting.status_transitions]
            last_error = (meeting.raw.get("data") or {}).get("last_error") or {}
            if last_error.get("reason"):
                lines.append(f"error: {last_error['reason']}")
            log_text = "\n".join(lines) if lines else "(no activity logged yet)"
        # Modal text objects cap at 3000 chars -- keep the most recent activity if a log is long.
        if len(log_text) > 2900:
            log_text = "...\n" + log_text[-2900:]
        client.views_open(
            trigger_id=body["trigger_id"],
            view={
                "type": "modal",
                "title": {"type": "plain_text", "text": "Activity log"},
                "close": {"type": "plain_text", "text": "Close"},
                "blocks": [
                    {"type": "section", "text": {"type": "mrkdwn", "text": f"*{title}*"}},
                    {"type": "section", "text": {"type": "mrkdwn", "text": f"```{log_text}```"}},
                ],
            },
        )

    def _on_cancel_meeting(self, ack, body: dict, action: dict, client, logger) -> None:
        ack()
        meeting_id, _, filter_text = action["value"].partition("|")
        channel = body["channel"]["id"]
        message_ts = body["message"]["ts"]
        user_id = body.get("user", {}).get("id")
        logger.info("vexa_cancel_meeting clicked: meeting_id=%s user=%s", meeting_id, user_id)
        try:
            self.client.delete_meeting(meeting_id)
        except VexaAPIError as exc:
            try:
                client.chat_postEphemeral(channel=channel, user=user_id, text=f"Could not cancel meeting {meeting_id}: {exc}")
            except Exception as post_exc:  # noqa: BLE001
                print(f"[slack] could not post cancel-failure ephemeral: {post_exc!r}", file=sys.stderr)
            return
        blocks = self._build_queue_blocks(filter_text or None)
        client.chat_update(channel=channel, ts=message_ts, blocks=blocks, text="Meeting queue")

    # -- /vexa-cleanup ------------------------------------------------------------------------
    #
    # Ephemeral (only visible to whoever ran it) -- this mirrors the planner UI's own
    # "Clean up everything" button 1:1, including its confirm-before-destroy step, via Slack's
    # native `confirm` field on the button instead of a JS confirm() dialog. The actual cleanup
    # logic lives in core/cleanup.py's run_cleanup(), shared with the planner UI.

    _CLEANUP_WARNING = (
        "This cancels every still-planned meeting, deletes local recording/transcript files, "
        "hides finished meetings/recordings from the queue view, and prunes dead watch-state "
        "entries. This cannot be undone."
    )

    def _on_vexa_cleanup(self, ack, respond, logger) -> None:
        ack()
        respond(
            response_type="ephemeral",
            text=self._CLEANUP_WARNING,
            blocks=[
                {"type": "section", "text": {"type": "mrkdwn", "text": f":broom: {self._CLEANUP_WARNING}"}},
                {
                    "type": "actions",
                    "elements": [
                        {
                            "type": "button",
                            "text": {"type": "plain_text", "text": "Clean up everything"},
                            "style": "danger",
                            "action_id": "vexa_confirm_cleanup",
                            "confirm": {
                                "title": {"type": "plain_text", "text": "Clean up everything?"},
                                "text": {"type": "plain_text", "text": self._CLEANUP_WARNING},
                                "confirm": {"type": "plain_text", "text": "Clean up"},
                                "deny": {"type": "plain_text", "text": "Nevermind"},
                            },
                        }
                    ],
                },
            ],
        )

    def _cleanup_in_background(self, respond, user_id: str | None) -> None:
        try:
            summary = run_cleanup(self.client, self.watch_state, self.settings)
            text = f":white_check_mark: Cleanup complete.\n{summary}"
        except Exception as exc:  # noqa: BLE001 -- must still tell the person who confirmed it
            print(f"[slack] run_cleanup crashed: {exc!r}", file=sys.stderr)
            text = f":warning: Cleanup failed: {exc}"
        try:
            respond(response_type="ephemeral", replace_original=True, text=text)
        except Exception as exc:  # noqa: BLE001 -- cosmetic notification, must not raise into the thread
            print(f"[slack] could not post cleanup result: {exc!r}", file=sys.stderr)

    def _on_confirm_cleanup(self, ack, body: dict, respond, logger) -> None:
        ack()
        user_id = body.get("user", {}).get("id")
        logger.info("vexa_confirm_cleanup clicked by user=%s", user_id)
        respond(
            response_type="ephemeral",
            replace_original=True,
            text=":broom: Cleaning up...",
        )
        threading.Thread(target=self._cleanup_in_background, args=(respond, user_id), daemon=True).start()

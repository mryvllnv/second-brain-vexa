"""
MeetingCardFormatter -- builds the Slack message payloads for the meeting workflow. Kept
separate from MeetingWorkflow (orchestration) on purpose: this class only ever turns already-known
facts into Slack payloads, it never calls the Vexa API or touches watch state itself.

Each meeting gets exactly ONE Slack message for its whole lifecycle, split into two independently
updated parts:
  - top-level `text` -- the durable facts (title, id, join link, requester). Set once, at
    dispatch time, and never edited again after that -- see new_card_kwargs().
  - the colored `attachments` card -- the current STATUS (awaiting a decision, sending, stopped,
    outcome, etc.) plus whatever action button applies right now. This is the only part that
    changes on every click or automated report -- see update_card_status_kwargs().

`blocks`/`attachments` are ALWAYS explicit in both kwargs builders below -- never omitted --
because live testing showed Slack's chat_update does NOT clear a previously-set `attachments` (or
`blocks`) when the key is simply left out of the call; it keeps whatever was there before. That's
what caused a real, live bug: a "Stop bot" button that survived a chat_update meant to remove it.
"""

from __future__ import annotations

from datetime import datetime, timezone

from ..core.models import Meeting


class MeetingCardFormatter:
    @staticmethod
    def id_display(native_id: str | None, meeting_id: str) -> str:
        """How a meeting id shows up in a Slack message. Always prefer the native id (the
        Teams/Meet/Zoom id) over Vexa's own internal record id. Wrapped in backticks deliberately
        -- Slack has been observed auto-linking/reformatting long all-digit tokens in plain
        message text, and backticks stop that while keeping the id copy-pasteable."""
        return f"`{native_id}`" if native_id else f"meeting {meeting_id}"

    @staticmethod
    def parse_iso(iso_ts: str | None) -> datetime | None:
        if not iso_ts:
            return None
        try:
            dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        except ValueError:
            return None
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt

    @classmethod
    def format_ts(cls, iso_ts: str | None) -> str | None:
        dt = cls.parse_iso(iso_ts)
        return dt.strftime("%Y-%m-%d %H:%M UTC") if dt else None

    @classmethod
    def format_duration(cls, started_at: str | None, ended_at: str | None) -> str | None:
        """"1h 4m 12s"-style duration, or the smallest applicable unit -- None if either end is
        missing/unparseable or the result would be negative (clock skew, not a real duration)."""
        start, end = cls.parse_iso(started_at), cls.parse_iso(ended_at)
        if not start or not end:
            return None
        total_seconds = int(round((end - start).total_seconds()))
        if total_seconds < 0:
            return None
        hours, remainder = divmod(total_seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        if hours:
            return f"{hours}h {minutes}m {seconds}s"
        if minutes:
            return f"{minutes}m {seconds}s"
        return f"{seconds}s"

    @staticmethod
    def minutes_until(iso_ts: str) -> float:
        ts = iso_ts.replace("Z", "+00:00")
        target = datetime.fromisoformat(ts)
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        return (target - datetime.now(timezone.utc)).total_seconds() / 60

    @classmethod
    def relative_when_display(cls, scheduled_at: str | None) -> str:
        when_display = cls.format_ts(scheduled_at) or scheduled_at or "unknown"
        try:
            minutes_out = cls.minutes_until(scheduled_at) if scheduled_at else None
        except ValueError:
            minutes_out = None
        if minutes_out is not None:
            if minutes_out >= 0:
                when_display += f" (in ~{round(minutes_out)} min)"
            else:
                when_display += f" (started ~{round(-minutes_out)} min ago)"
        return when_display

    @staticmethod
    def detail_text(
        title: str,
        id_display: str,
        meeting_url: str | None = None,
        requester_id: str | None = None,
        scheduled_display: str | None = None,
    ) -> str:
        """The MAIN message's top-level text -- durable facts, never touched again once set. See
        module docstring."""
        lines = [f"📅 *{title}*", f"🆔 Meeting: {id_display}"]
        if meeting_url:
            lines.append(f"🔗 <{meeting_url}|Join meeting>")
        if scheduled_display:
            lines.append(f"🕒 Starts: {scheduled_display}")
        if requester_id:
            lines.append(f"👤 Requested by: <@{requester_id}>")
        return "\n".join(lines)

    @staticmethod
    def attachment(text: str, color: str | None, action_elements: list[dict] | None = None) -> dict:
        """One Slack "attachment" -- the classic mechanism for a colored vertical sidebar on a
        message. "good"/"danger"/"warning" are Slack's own built-in named colors. color=None
        renders a plain, uncolored card (used for "awaiting a decision", where none of
        good/danger/warning fits)."""
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]
        if action_elements:
            blocks.append({"type": "actions", "elements": action_elements})
        attachment = {"blocks": blocks}
        if color:
            attachment["color"] = color
        return attachment

    @staticmethod
    def friendly_stop_reason(reason: str | None) -> str | None:
        """Vexa's own completion_reason for how a meeting ended -- e.g. "evicted" (host removed
        the bot), "left_alone" (its silence-based auto-leave). Shown as-is (just de-slugged, no
        remapping to invented wording) since it's already a short, safe status keyword, not a
        stack trace -- and this project shouldn't guess at exact enum values Vexa may add or
        rename. None (no line shown at all) when Vexa didn't report one, e.g. a bot manually
        stopped from Slack/the planner UI before Vexa itself ever noticed a reason to end it."""
        if not reason:
            return None
        return reason.replace("_", " ").strip()

    @staticmethod
    def friendly_transcript_failure(error: str | None) -> str:
        """Short, non-technical reason for the Slack card. The literal exception text (API
        tracebacks, hostnames, env var names) is already in the server logs -- see
        MeetingWorkflow._fetch_transcript_node's own print() -- so it doesn't need to also show up
        in a chat message read by non-engineers."""
        text = (error or "").lower()
        if "0 segments" in text:
            return "the transcription service didn't produce any text for this meeting"
        if "no platform/native id" in text:
            return "meeting details were incomplete"
        if "failed:" in text or "connection" in text or "timed out" in text or "timeout" in text:
            return "couldn't reach the transcription service"
        return "an unexpected error occurred"

    @staticmethod
    def retry_action_element(native_id: str | None) -> dict | None:
        """The "Retry" button element for a failure message, instead of requiring
        "@Bot send vexa <id>" typed by hand. None when no native id is known -- nothing to retry
        against."""
        if not native_id:
            return None
        return {
            "type": "button",
            "text": {"type": "plain_text", "text": "Retry"},
            "action_id": "vexa_retry_dispatch",
            "value": native_id,
        }

    @staticmethod
    def new_card_kwargs(channel: str, detail_text: str, attachment: dict) -> dict:
        """Kwargs for posting a card for the first time, OR for the one later edit that's allowed
        to (re)establish its frozen top-level detail text -- specifically the moment a meeting
        goes from "just a prompt" to "actually being sent" and its requester becomes known. No
        other call site should use this on an existing message; every later state change must use
        update_card_status_kwargs instead, which leaves `text` alone."""
        return {
            "channel": channel,
            "text": detail_text,
            "blocks": [],
            "attachments": [attachment],
            "unfurl_links": False,
            "unfurl_media": False,
        }

    @staticmethod
    def update_card_status_kwargs(channel: str, message_ts: str, attachment: dict) -> dict:
        """Kwargs for every update to a card AFTER its detail text is already frozen -- Stop bot,
        Retry, decline, outcome, stuck-admission, and interim "sending/stopping/retrying..."
        feedback all use this. `text` is deliberately absent (not even an empty string) -- Slack
        leaves an omitted key untouched, not cleared, which is exactly what's wanted for the
        frozen detail line. This is the concrete enforcement point for "every button click updates
        the attachment card, not the main message" -- it's structurally incapable of touching
        `text`."""
        return {"channel": channel, "ts": message_ts, "blocks": [], "attachments": [attachment]}

    # -- convenience builders for the specific card states this workflow uses -------------

    @classmethod
    def prompt_card(cls, channel: str, meeting: Meeting, meeting_id: str, meeting_url: str) -> dict:
        id_display = cls.id_display(meeting.native_meeting_id, meeting_id)
        title = meeting.display_title()
        when_display = cls.relative_when_display(meeting.scheduled_at)
        detail = cls.detail_text(title, id_display, meeting_url, scheduled_display=when_display)
        status_text = "❓ Send Vexa to record this meeting?"
        yes_value = f"{meeting_id}|{meeting.native_meeting_id or ''}|{meeting.platform or ''}|{title}|{meeting_url}"
        no_value = f"{meeting_id}|{meeting.native_meeting_id or ''}|{title}"
        buttons = [
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Yes, send Vexa"},
                "style": "primary",
                "action_id": "vexa_join_yes",
                "value": yes_value,
            },
            {"type": "button", "text": {"type": "plain_text", "text": "No"}, "action_id": "vexa_join_no", "value": no_value},
        ]
        return cls.new_card_kwargs(channel, detail, cls.attachment(status_text, None, buttons))

    @classmethod
    def dispatch_card(
        cls,
        *,
        channel: str,
        title: str,
        meeting_id: str,
        native_id: str | None,
        platform: str | None,
        meeting_url: str | None,
        requester_id: str | None,
        success: bool,
        error: str | None,
    ) -> tuple[dict, str]:
        """Returns (kwargs, status_text) -- status_text is the short verb-led status line, callers
        may want it separately for logging."""
        id_display = cls.id_display(native_id, meeting_id)
        detail = cls.detail_text(title, id_display, meeting_url, requester_id)
        if success:
            status_text = f"🚀 *Sending Vexa* — \"{title}\"\n📼 I'll report back here once the meeting ends and the recording is confirmed."
            color = "good"
        else:
            status_text = f"❌ *Failed to send Vexa* — \"{title}\"\n⚠️ Error: {error}"
            color = "danger"

        has_stop_button = bool(success and platform and native_id)
        if has_stop_button:
            action_elements = [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Stop bot"},
                    "style": "danger",
                    "action_id": "vexa_stop_bot",
                    "value": f"{meeting_id}|{platform}|{native_id}|{title}",
                }
            ]
        elif not success:
            retry_element = cls.retry_action_element(native_id)
            action_elements = [retry_element] if retry_element else None
        else:
            action_elements = None

        return cls.new_card_kwargs(channel, detail, cls.attachment(status_text, color, action_elements)), status_text

    @classmethod
    def outcome_card(
        cls,
        *,
        title: str,
        native_id: str | None,
        outcome,
        transcript_saved: bool = False,
        transcript_segments: int | None = None,
        transcript_error: str | None = None,
    ) -> dict:
        """transcript_* args are only ever populated when a recording actually succeeded --
        MeetingWorkflow only attempts a transcript fetch after outcome.success is True. All three
        left at their defaults renders no transcript line at all (transcription disabled, or no
        native id/platform to fetch by)."""
        started_display = cls.format_ts(outcome.started_at) or "not available"
        ended_display = cls.format_ts(outcome.ended_at) or "not available"
        duration_display = cls.format_duration(outcome.started_at, outcome.ended_at) or "not available"
        if outcome.success:
            lines = [
                f"👋 *Bot has left the meeting* — \"{title}\"",
                f"🕒 Started: {started_display}",
                f"🕔 Ended: {ended_display}",
                f"⏱️ Duration: {duration_display}",
            ]
            if transcript_saved:
                noun = "segment" if transcript_segments == 1 else "segments"
                lines.append(f"📼 Status: recording and transcript saved ({transcript_segments} {noun})")
            elif transcript_error:
                lines.append(
                    f"📼 Status: recording saved — transcript not saved "
                    f"({cls.friendly_transcript_failure(transcript_error)})"
                )
            else:
                lines.append("📼 Status: recording saved")
            return cls.attachment("\n".join(lines), "good")
        status_text = (
            f"❌ *Recording failed* — \"{title}\"\n"
            f"🕒 Started: {started_display}\n"
            f"🕔 Ended: {ended_display}\n"
            f"⏱️ Duration: {duration_display}\n"
            f"⚠️ Reason: {cls.friendly_stop_reason(outcome.reason) or 'unknown'}"
        )
        retry_element = cls.retry_action_element(native_id)
        return cls.attachment(status_text, "danger", [retry_element] if retry_element else None)

    @classmethod
    def stop_card(cls, *, title: str, who: str, started_at: str | None) -> dict:
        """The immediate response to a manual Stop-bot click -- deliberately NOT the final word on
        this meeting. The watch stays registered after this (see SlackMeetingBot._stop_bot_in_background),
        so MeetingWorkflow's normal outcome poller replaces this same card in place with the real
        Recording saved/failed + transcript result once Vexa finishes flushing/uploading, exactly
        like the outcome card above it looks."""
        started_display = cls.format_ts(started_at) or "not available"
        lines = [
            f"🛑 *Stopped{who}* — \"{title}\"",
            f"🕒 Started: {started_display}",
            "📼 Status: waiting for Vexa to confirm the final recording (this message updates once it does)",
        ]
        return cls.attachment("\n".join(lines), "warning")

    @classmethod
    def stuck_stopping_card(cls, *, title: str, native_id: str | None, elapsed_minutes: float) -> dict:
        """Vexa sometimes never flips a bot's status out of "stopping" on its own -- observed live
        when a host removes the bot directly from the meeting UI instead of a Stop-bot click.
        MeetingWorkflow.report_and_resolve_stuck_stopping_once() re-issues stop_bot() once as a
        nudge before giving up and posting this."""
        status_text = (
            f"⏱️ *Bot stuck leaving the meeting* — \"{title}\"\n"
            f"⚠️ Vexa never confirmed the bot actually left, even after an automatic retry\n"
            f"🛑 Gave up after {elapsed_minutes:.0f} min stuck at status=stopping -- check Vexa directly"
        )
        retry_element = cls.retry_action_element(native_id)
        return cls.attachment(status_text, "danger", [retry_element] if retry_element else None)

    @classmethod
    def stuck_admission_card(cls, *, title: str, native_id: str | None, elapsed_minutes: float, status: str) -> dict:
        status_text = (
            f"⏱️ *Bot never joined* — \"{title}\"\n"
            f"⚠️ Admission was ignored, or the meeting no longer exists\n"
            f"🛑 Gave up after {elapsed_minutes:.0f} min stuck at status={status}"
        )
        retry_element = cls.retry_action_element(native_id)
        return cls.attachment(status_text, "danger", [retry_element] if retry_element else None)

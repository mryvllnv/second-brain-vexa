"""
WatchStateStore -- tiny file-backed shared state for the Slack meeting-reminder workflow.

Why a file and not an in-memory dict: MeetingWorkflow's poller loop (its own process),
SlackMeetingBot's button/mention handlers (a DIFFERENT process), and WebhookServer's optional
receiver (a THIRD process) all need to see the same watch list -- whichever process dispatches a
bot writes an entry, the poller (or the webhook receiver, as a fast path) reads/clears it once
that meeting finishes. In-memory state can't cross a process boundary.

Every write goes through _locked_state(), which holds an exclusive flock() for the entire
load-modify-save cycle -- a plain read-then-write with no locking at all was tried first, on the
theory that "only the Slack process adds a watch, only the poller removes one, so they never
touch the same key." Confirmed live to be wrong: a watch added by one process vanished moments
later because a different process's own unrelated write (a different key entirely) raced it and
won, silently overwriting the just-added watch with a snapshot that predated it. flock is
advisory and POSIX-only (fine -- this project only targets macOS/Linux self-host).

Reads (is_prompted, get_thread, is_declined, list_watches) don't take the lock -- a read racing a
write can only see slightly-stale data, never corrupt/lost data, so that's an acceptable tradeoff
for not serializing every read behind every writer.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
from datetime import datetime, timezone
from pathlib import Path

_DEFAULT_STATE = {"prompted": {}, "watching": {}, "cleared_meetings": []}


class WatchStateStore:
    def __init__(self, path: Path):
        self._path = Path(path)

    # -- internal -------------------------------------------------------------------

    @staticmethod
    def _normalize(state: dict) -> dict:
        # Backward-compat: state files written before Slack-thread tracking stored "prompted" as
        # a plain list of ids with no thread/channel info.
        if isinstance(state.get("prompted"), list):
            state["prompted"] = {mid: {} for mid in state["prompted"]}
        state.setdefault("prompted", {})
        state.setdefault("watching", {})
        state.setdefault("cleared_meetings", [])
        return state

    def _load(self) -> dict:
        if not self._path.exists():
            return dict(_DEFAULT_STATE)
        raw = self._path.read_text()
        state = json.loads(raw) if raw.strip() else dict(_DEFAULT_STATE)
        return self._normalize(state)

    @contextlib.contextmanager
    def _locked_state(self):
        """Exclusive-locks the state file for one full load-modify-save cycle. Yields the parsed
        dict for the caller to mutate in place; writes it back (truncate + rewrite) before
        releasing the lock."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.touch(exist_ok=True)
        with open(self._path, "r+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                raw = f.read()
                state = self._normalize(json.loads(raw) if raw.strip() else dict(_DEFAULT_STATE))
                yield state
                f.seek(0)
                f.truncate()
                f.write(json.dumps(state, indent=2))
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    # -- prompted -----------------------------------------------------------------------

    def is_prompted(self, meeting_id) -> bool:
        return str(meeting_id) in self._load()["prompted"]

    def mark_prompted(self, meeting_id, *, thread_ts: str | None = None, channel: str | None = None) -> None:
        with self._locked_state() as state:
            key = str(meeting_id)
            entry = state["prompted"].get(key, {})
            if thread_ts:
                entry["thread_ts"] = thread_ts
            if channel:
                entry["channel"] = channel
            state["prompted"][key] = entry

    def get_thread(self, meeting_id) -> dict | None:
        """{"thread_ts": ..., "channel": ...} for a meeting that was prompted through the normal
        flow, so a later reply can thread under that original message. None if this meeting was
        never prompted that way."""
        entry = self._load()["prompted"].get(str(meeting_id))
        return entry or None

    def mark_declined(self, meeting_id) -> None:
        """Call when someone clicks "No" -- without this, a declined meeting and one still
        genuinely awaiting a response are indistinguishable to every reader of this file."""
        with self._locked_state() as state:
            key = str(meeting_id)
            entry = state["prompted"].get(key, {})
            entry["declined"] = True
            state["prompted"][key] = entry

    def is_declined(self, meeting_id) -> bool:
        entry = self._load()["prompted"].get(str(meeting_id))
        return bool(entry and entry.get("declined"))

    def remove_prompted(self, meeting_id) -> None:
        """Drop a meeting's prompted-marker entirely -- used by the planner UI's cleanup button to
        reset the queue view for meetings that got cancelled/deleted, not part of the normal
        prompt/dispatch/outcome flow (which never removes "prompted", by design, to avoid
        re-prompting)."""
        with self._locked_state() as state:
            state["prompted"].pop(str(meeting_id), None)

    # -- watching -----------------------------------------------------------------------

    def add_watch(
        self,
        meeting_id,
        *,
        channel: str,
        title: str,
        thread_ts: str | None = None,
        native_id: str | None = None,
        platform: str | None = None,
        card_message_ts: str | None = None,
    ) -> None:
        """Call right after a successful dispatch -- registers the meeting for the poller's
        post-meeting outcome check and its stuck-admission check (which needs dispatched_at to
        know how long the bot has been waiting to get in). card_message_ts identifies the ONE
        Slack message that carries this meeting's whole lifecycle -- report_outcome and the
        stuck-admission report edit that exact message in place with the final result."""
        with self._locked_state() as state:
            state["watching"][str(meeting_id)] = {
                "channel": channel,
                "title": title,
                "thread_ts": thread_ts,
                "native_id": native_id,
                "platform": platform,
                "card_message_ts": card_message_ts,
                "dispatched_at": datetime.now(timezone.utc).isoformat(),
            }

    def list_watches(self) -> dict:
        return self._load()["watching"]

    def read_all(self) -> dict:
        """Full {"prompted": ..., "watching": ...} snapshot -- for read-only consumers (the
        planner UI) that need to inspect both sections at once."""
        return self._load()

    def remove_watch(self, meeting_id) -> None:
        with self._locked_state() as state:
            state["watching"].pop(str(meeting_id), None)

    # -- cleared meetings -----------------------------------------------------------------
    #
    # Vexa's own API has no "delete a completed/failed meeting or recording" endpoint (only
    # still-scheduled ones are deletable -- see VexaClient.delete_meeting's docstring), so the
    # planner UI's own "Clean up everything" button has no way to make a terminal meeting actually
    # vanish from GET /meetings or GET /recordings. This is the workaround: a locally-remembered
    # set of meeting ids the person explicitly asked to clear, which the planner UI's own rendering
    # filters out client-side -- Vexa still has the record, but this UI stops showing it.

    def mark_meetings_cleared(self, meeting_ids) -> None:
        with self._locked_state() as state:
            existing = set(state["cleared_meetings"])
            existing.update(str(mid) for mid in meeting_ids if mid is not None)
            state["cleared_meetings"] = sorted(existing)

    def cleared_meeting_ids(self) -> set[str]:
        return set(self._load()["cleared_meetings"])

    def mark_stopping_nudge_sent(self, meeting_id) -> None:
        """Records that report_and_resolve_stuck_stopping_once() already re-issued stop_bot()
        once for this watch -- so a bot genuinely stuck in Vexa's "stopping" status only gets
        nudged once before the poller gives up and reports it, instead of hammering DELETE /bots
        every tick forever."""
        with self._locked_state() as state:
            key = str(meeting_id)
            if key in state["watching"]:
                state["watching"][key]["stopping_nudge_sent"] = True

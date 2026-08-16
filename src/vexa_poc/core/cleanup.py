"""
run_cleanup() -- the shared "reset everything for testing" routine behind both the planner UI's
"Clean up everything" button (web/planner_ui.py) and the Slack `/vexa-cleanup` command
(slack/planner_commands.py). Extracted out of planner_ui.py so this destructive, multi-step logic
lives in exactly one place instead of being copy-pasted between an HTTP handler and a Slack action
handler -- a bug fixed here fixes it for both entry points at once.

Cancels every still-cancelable ("scheduled"/"idle") meeting in Vexa's own queue, wipes every local
recording/transcript file, hides every terminal (completed/failed) meeting and its recording from
this project's own views (Vexa has no endpoint to delete those, only still-scheduled ones -- see
VexaClient.delete_meeting's docstring), and prunes dead watch-state entries. Never raises -- each
step is independently guarded so one failure doesn't hide the others' results from whoever ran it.
"""

from __future__ import annotations

from pathlib import Path

from ..vexa.api_client import VexaClient
from .exceptions import VexaAPIError
from .settings import Settings
from .watch_state import WatchStateStore


def _wipe_dir(directory: Path) -> int:
    """Delete every file directly inside `directory` (recordings/transcripts + their ledgers and
    .master.json sidecars) -- not the directory itself, so RecordingDownloader/TranscriptDownloader
    don't have to recreate it on next use."""
    directory = Path(directory)
    if not directory.exists():
        return 0
    removed = 0
    for path in directory.iterdir():
        if path.is_file():
            try:
                path.unlink()
                removed += 1
            except OSError as exc:
                print(f"[cleanup] could not delete {path}: {exc}")
    return removed


def _prune_dead_watch_state(client: VexaClient, watch_state: WatchStateStore) -> int:
    """Remove "watching"/"prompted" entries for meetings that are already terminal or no longer
    resolvable at all -- a safety net for watches that should have been cleared by the normal
    outcome flow but weren't (e.g. a crash mid-report), not something a healthy run needs."""
    state = watch_state.read_all()
    status_cache: dict[str, bool] = {}

    def is_dead(meeting_id: str) -> bool:
        if meeting_id not in status_cache:
            try:
                meeting = client.get_meeting(meeting_id)
                status_cache[meeting_id] = meeting.status in ("completed", "failed")
            except VexaAPIError:
                status_cache[meeting_id] = True  # can't resolve it anymore -- treat as dead
        return status_cache[meeting_id]

    pruned = 0
    for meeting_id in list(state.get("watching", {}).keys()):
        if is_dead(meeting_id):
            watch_state.remove_watch(meeting_id)
            pruned += 1
    for meeting_id in list(state.get("prompted", {}).keys()):
        if is_dead(meeting_id):
            watch_state.remove_prompted(meeting_id)
            pruned += 1
    return pruned


def run_cleanup(client: VexaClient, watch_state: WatchStateStore, settings: Settings) -> str:
    """Runs the full cleanup sweep and returns a human-readable summary, one line per step. Never
    raises -- callers (an HTTP handler, a Slack message) can always show the returned text as-is."""
    lines: list[str] = []

    cancelled = 0
    try:
        for meeting in client.list_scheduled_meetings():
            if not meeting.id:
                continue
            try:
                client.delete_meeting(meeting.id)
                cancelled += 1
            except VexaAPIError:
                continue  # already claimed/terminal between listing and delete -- fine, skip
        lines.append(f"Cancelled {cancelled} planned meeting(s) from the queue.")
    except VexaAPIError as exc:
        lines.append(f"Could not list/cancel planned meetings: {exc}")

    try:
        terminal_ids = {m.id for m in client.list_meetings() if m.id and m.status in ("completed", "failed")}
        recording_meeting_ids = {r.meeting_id for r in client.list_recordings() if r.meeting_id}
        to_clear = terminal_ids | recording_meeting_ids
        watch_state.mark_meetings_cleared(to_clear)
        lines.append(f"Cleared {len(to_clear)} finished meeting(s)/recording(s) from the tables above.")
    except VexaAPIError as exc:
        lines.append(f"Could not clear finished meetings/recordings from view: {exc}")

    try:
        recordings_removed = _wipe_dir(settings.recording_dir)
        lines.append(f"Deleted {recordings_removed} local recording file(s).")
    except Exception as exc:  # noqa: BLE001 -- report, don't let it block the remaining steps
        lines.append(f"Could not clear recordings: {exc}")

    try:
        transcripts_removed = _wipe_dir(settings.transcript_dir)
        lines.append(f"Deleted {transcripts_removed} local transcript file(s).")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"Could not clear transcripts: {exc}")

    try:
        pruned = _prune_dead_watch_state(client, watch_state)
        noun = "entry" if pruned == 1 else "entries"
        lines.append(f"Pruned {pruned} dead watch-state {noun}.")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"Could not prune watch state: {exc}")

    return "\n".join(lines)

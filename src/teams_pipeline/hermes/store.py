"""
ProcessedMeetingsStore -- tiny fcntl-locked JSON ledger of which calendar event ids this pipeline
has already summarized, so teams/workflow.py's check_finished_meetings_once() doesn't re-process
(and re-post) the same meeting every poller tick.

Named store.py to mirror the original vendored Hermes plugin's store.py (job-state persistence)
role, even though this is much smaller -- a plain set of ids, not a durable multi-stage job state
machine, since there's no multi-stage job here anymore (no Graph notification, no separate
resolving/fetching/transcribing states to persist across restarts) -- just "processed or not."
"""

from __future__ import annotations

import fcntl
import json
from pathlib import Path


class ProcessedMeetingsStore:
    def __init__(self, path: Path):
        self._path = Path(path)

    def _load(self) -> set[str]:
        if not self._path.exists():
            return set()
        raw = self._path.read_text()
        return set(json.loads(raw)) if raw.strip() else set()

    def is_processed(self, event_id: str) -> bool:
        return str(event_id) in self._load()

    def mark_processed(self, event_id: str) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.touch(exist_ok=True)
        with open(self._path, "r+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                raw = f.read()
                ids = set(json.loads(raw)) if raw.strip() else set()
                ids.add(str(event_id))
                f.seek(0)
                f.truncate()
                f.write(json.dumps(sorted(ids), indent=2))
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

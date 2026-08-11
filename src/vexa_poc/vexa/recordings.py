"""
RecordingDownloader -- fetches a finished recording's audio from Vexa and saves it locally.
Shared by the `get-recording`/`watch-recordings` CLI tools and the planner UI's browser-download
endpoint, so the "download + guess a file extension + update the ledger" logic lives in one place.
"""

from __future__ import annotations

import json
import mimetypes
from pathlib import Path

from .api_client import VexaClient
from ..core.exceptions import VexaAPIError
from ..core.models import Recording

_EXTENSION_BY_CONTENT_TYPE = {
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "video/webm": "webm",
    "audio/webm": "webm",
    "video/mp4": "mp4",
    "audio/mp4": "mp4",
}


class RecordingDownloader:
    def __init__(self, client: VexaClient, recording_dir: Path):
        self.client = client
        self.recording_dir = Path(recording_dir)
        self.recording_dir.mkdir(parents=True, exist_ok=True)
        self._ledger_path = self.recording_dir / ".downloaded_ids"

    # -- ledger of already-downloaded ids, so watch/sync only fetches new ones ------------

    def _read_ledger(self) -> set[str]:
        if not self._ledger_path.exists():
            return set()
        return {line.strip() for line in self._ledger_path.read_text().splitlines() if line.strip()}

    def already_downloaded(self, recording_id: str) -> bool:
        return str(recording_id) in self._read_ledger()

    def _mark_downloaded(self, recording_id: str) -> None:
        existing = self._read_ledger()
        if str(recording_id) in existing:
            return
        with open(self._ledger_path, "a") as f:
            f.write(f"{recording_id}\n")

    # -- local file lookups -----------------------------------------------------------------

    def local_path(self, recording_id: str) -> Path | None:
        """An already-downloaded recording file for this id, if one exists on disk."""
        prefix = f"{recording_id}."
        for path in sorted(self.recording_dir.iterdir()):
            if path.is_file() and path.name.startswith(prefix) and not path.name.endswith(".master.json"):
                return path
        return None

    # -- downloading --------------------------------------------------------------------------

    def download(self, recording_id: str) -> Path:
        """Fetch one finished recording's master metadata + media and save both locally --
        <id>.master.json plus <id>.<ext>, extension guessed from the response's Content-Type
        (more robust than shelling out to the `file` command, and works even when the response
        never touches disk unparsed)."""
        master = self.client.get_recording_master(recording_id)
        (self.recording_dir / f"{recording_id}.master.json").write_text(json.dumps(master, indent=2))

        raw_url = master.get("raw_url") or ""
        if not raw_url:
            raise VexaAPIError(f"no raw_url in master metadata response for recording {recording_id}")

        response = self.client.download_recording_media(raw_url)
        content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip()
        ext = _EXTENSION_BY_CONTENT_TYPE.get(content_type) or (mimetypes.guess_extension(content_type) or ".audio").lstrip(".")
        out_path = self.recording_dir / f"{recording_id}.{ext}"
        with open(out_path, "wb") as f:
            for chunk in response.iter_content(chunk_size=1 << 16):
                f.write(chunk)

        self._mark_downloaded(recording_id)
        return out_path

    def sync_completed(self) -> list[Recording]:
        """Download every completed recording not already in the ledger. Meant to be called on a
        schedule (cron/launchd) -- see the watch-recordings CLI. Returns the recordings that were
        newly downloaded this call."""
        newly_downloaded = []
        for recording in self.client.list_recordings():
            if recording.status != "completed" or recording.id is None:
                continue
            if self.already_downloaded(recording.id):
                continue
            self.download(recording.id)
            newly_downloaded.append(recording)
        return newly_downloaded

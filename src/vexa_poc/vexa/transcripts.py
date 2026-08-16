"""
TranscriptDownloader -- fetches a finished meeting's diarized transcript from Vexa and saves it
locally. Mirrors RecordingDownloader's shape on purpose (ledger of already-downloaded ids, a
local_path() lookup, a download() that both fetches and persists) -- shared by MeetingWorkflow's
automatic outcome-time save, the planner UI's browser-download button, and the
`vexa-get-transcript` CLI tool, so the "fetch + write + ledger" logic lives in one place.

Keyed by (platform, native_meeting_id) rather than a single numeric id -- GET /transcripts is a
platform+native-id route (see VexaClient.get_transcript), unlike /recordings which has its own
internal numeric id.
"""

from __future__ import annotations

import json
from pathlib import Path

from .api_client import VexaClient
from ..core.exceptions import VexaAPIError
from ..core.models import Transcript


class TranscriptDownloader:
    def __init__(self, client: VexaClient, transcript_dir: Path):
        self.client = client
        self.transcript_dir = Path(transcript_dir)
        self.transcript_dir.mkdir(parents=True, exist_ok=True)
        self._ledger_path = self.transcript_dir / ".downloaded_ids"

    # -- ledger of already-downloaded (platform, native_id) pairs -------------------------

    @staticmethod
    def _ledger_key(platform: str, native_meeting_id: str) -> str:
        return f"{platform}/{native_meeting_id}"

    @staticmethod
    def _file_stem(platform: str, native_meeting_id: str) -> str:
        # "/" isn't filesystem-safe -- flatten the same key used in the ledger into a filename.
        return f"{platform}_{native_meeting_id}"

    def _read_ledger(self) -> set[str]:
        if not self._ledger_path.exists():
            return set()
        return {line.strip() for line in self._ledger_path.read_text().splitlines() if line.strip()}

    def already_downloaded(self, platform: str, native_meeting_id: str) -> bool:
        return self._ledger_key(platform, native_meeting_id) in self._read_ledger()

    def _mark_downloaded(self, platform: str, native_meeting_id: str) -> None:
        key = self._ledger_key(platform, native_meeting_id)
        if key in self._read_ledger():
            return
        with open(self._ledger_path, "a") as f:
            f.write(f"{key}\n")

    # -- local file lookups -----------------------------------------------------------------

    def local_path(self, platform: str, native_meeting_id: str) -> Path | None:
        """The flattened, human-readable .txt transcript for this meeting, if already saved --
        what the planner UI's download link and the CLI tool hand back without re-fetching."""
        candidate = self.transcript_dir / f"{self._file_stem(platform, native_meeting_id)}.txt"
        return candidate if candidate.exists() else None

    # -- downloading --------------------------------------------------------------------------

    def download(self, platform: str, native_meeting_id: str) -> tuple[Transcript, Path]:
        """Fetch the transcript and save both a full-fidelity <platform>_<id>.json (speaker/
        timing/confidence/word data intact -- everything Vexa returned) and a flattened, human-
        readable <platform>_<id>.txt (one line per segment) -- mirrors
        RecordingDownloader.download()'s "raw + convenient" pairing. Returns (Transcript, txt_path).

        Raises VexaAPIError if the segments list comes back empty -- a 200 with zero segments means
        transcription genuinely produced nothing (STT not actually reachable for this bot, or it
        failed silently), which callers need to treat as a failure, not a quiet no-op."""
        transcript = self.client.get_transcript(platform, native_meeting_id)
        if not transcript.segments:
            raise VexaAPIError(
                f"transcript for {platform}/{native_meeting_id} came back with 0 segments -- "
                "the transcription backend may not have been reachable for this bot, or produced "
                "nothing (check TRANSCRIPTION_SERVICE_URL/TOKEN on the Vexa side)"
            )

        stem = self._file_stem(platform, native_meeting_id)
        (self.transcript_dir / f"{stem}.json").write_text(json.dumps(transcript.raw, indent=2))

        lines = [
            f"[{(s.start or 0.0):7.1f}s] {s.speaker or 'unknown'}: {s.text}" for s in transcript.segments
        ]
        txt_path = self.transcript_dir / f"{stem}.txt"
        txt_path.write_text("\n".join(lines) + "\n")

        self._mark_downloaded(platform, native_meeting_id)
        return transcript, txt_path

    def sync_completed(self, completed_meetings: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """Given (platform, native_meeting_id) pairs for meetings already known to have finished
        (e.g. from RecordingDownloader.sync_completed()'s callers), download every transcript not
        already in the ledger. Returns the pairs newly downloaded this call. A per-meeting fetch
        failure is logged and skipped, not raised -- one bad transcript must not block the rest."""
        newly_downloaded: list[tuple[str, str]] = []
        for platform, native_meeting_id in completed_meetings:
            if not platform or not native_meeting_id:
                continue
            if self.already_downloaded(platform, native_meeting_id):
                continue
            try:
                self.download(platform, native_meeting_id)
            except VexaAPIError as exc:
                print(f"[transcripts] could not download transcript for {platform}/{native_meeting_id}: {exc}")
                continue
            newly_downloaded.append((platform, native_meeting_id))
        return newly_downloaded

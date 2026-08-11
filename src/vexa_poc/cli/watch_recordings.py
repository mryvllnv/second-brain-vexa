"""
Poll Vexa for finished recordings not yet downloaded, and save them to ./recordings/
automatically -- replaces running vexa-list-recordings + vexa-get-recording by hand after every
meeting. Meant to run on a schedule (cron / systemd timer / launchd), not as a long-lived
foreground loop.

Usage: vexa-watch-recordings

Example crontab entry (checks every 5 minutes):
    */5 * * * * cd /path/to/vexa-teams-transcript-poc && .venv/bin/vexa-watch-recordings >> transcripts/watch_recordings.log 2>&1

Keeps a ledger of already-downloaded recording ids at $RECORDING_DIR/.downloaded_ids (via
RecordingDownloader) so re-runs don't re-fetch the same audio.
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone

from ..vexa.api_client import VexaClient
from ..core.exceptions import VexaAPIError
from ..vexa.recordings import RecordingDownloader
from ..core.settings import Settings


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def main() -> None:
    settings = Settings.load()
    client = VexaClient.from_settings(settings)
    downloader = RecordingDownloader(client, settings.recording_dir)

    try:
        newly_downloaded = downloader.sync_completed()
    except VexaAPIError as exc:
        print(f"{_now()} watch_recordings: failed: {exc}", file=sys.stderr)
        sys.exit(1)

    if not newly_downloaded:
        print(f"{_now()} watch_recordings: no new completed recordings found.")
        return

    for recording in newly_downloaded:
        print(f"{_now()} watch_recordings: downloaded recording {recording.id} (meeting {recording.meeting_id})")

    print(f"{_now()} watch_recordings: check complete, {len(newly_downloaded)} new recording(s) downloaded.")


if __name__ == "__main__":
    main()

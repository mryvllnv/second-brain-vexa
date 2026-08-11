"""
Download a finished recording's audio to ./recordings/.

Usage: vexa-get-recording <recording_id>
    recording_id: from vexa-list-recordings
"""

from __future__ import annotations

import sys

from ..vexa.api_client import VexaClient
from ..core.exceptions import VexaAPIError
from ..vexa.recordings import RecordingDownloader
from ..core.settings import Settings


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: vexa-get-recording <recording_id>", file=sys.stderr)
        sys.exit(1)
    recording_id = sys.argv[1]

    settings = Settings.load()
    client = VexaClient.from_settings(settings)
    downloader = RecordingDownloader(client, settings.recording_dir)

    try:
        out_path = downloader.download(recording_id)
    except VexaAPIError as exc:
        print(f"Could not find/download recording {recording_id}: {exc}", file=sys.stderr)
        if exc.response_body:
            print(exc.response_body, file=sys.stderr)
        sys.exit(1)

    print(f"Saved recording {recording_id} -> {out_path}")


if __name__ == "__main__":
    main()

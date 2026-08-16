"""
Download a finished meeting's transcript to ./transcripts/.

Usage: vexa-get-transcript <native_meeting_id> [platform]
    native_meeting_id: the platform's own meeting id (see vexa-list-recordings / Slack messages)
    platform: defaults to VEXA_PLATFORM from config/.env

Note: MeetingWorkflow already fetches + saves the transcript automatically once a Slack-dispatched
meeting's outcome is confirmed -- this tool is for meetings dispatched outside that flow (e.g.
vexa-send-bot), or for re-fetching one by hand.
"""

from __future__ import annotations

import sys

from ..vexa.api_client import VexaClient
from ..core.exceptions import VexaAPIError
from ..vexa.transcripts import TranscriptDownloader
from ..core.settings import Settings


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: vexa-get-transcript <native_meeting_id> [platform]", file=sys.stderr)
        sys.exit(1)
    native_meeting_id = sys.argv[1]

    settings = Settings.load()
    platform = sys.argv[2] if len(sys.argv) > 2 else settings.vexa_platform
    client = VexaClient.from_settings(settings)
    downloader = TranscriptDownloader(client, settings.transcript_dir)

    try:
        transcript, out_path = downloader.download(platform, native_meeting_id)
    except VexaAPIError as exc:
        print(f"Could not find/download transcript for {platform}/{native_meeting_id}: {exc}", file=sys.stderr)
        if exc.response_body:
            print(exc.response_body, file=sys.stderr)
        sys.exit(1)

    speakers = ", ".join(transcript.speakers()) or "unknown"
    print(f"Saved transcript for {platform}/{native_meeting_id} -> {out_path}")
    print(f"{len(transcript.segments)} segments, {transcript.word_count()} words, speakers: {speakers}")


if __name__ == "__main__":
    main()

"""
Send the Vexa bot into a meeting in RECORD-ONLY mode.

Usage:
    vexa-send-bot "<full-teams-join-url>"     (recommended)
    vexa-send-bot <native_meeting_id>          (only if you already know the exact
                                                 Vexa-flavored id -- risky for Teams, see below)

IMPORTANT (per docs.vexa.ai/how-to/send-a-bot#microsoft-teams): passcode extraction for
Zoom/Teams links only happens when `meeting_url` is sent DIRECTLY on POST /bots -- the API parses
platform + native_meeting_id + passcode (for links that embed one, e.g. the newer
/meet/<id>?p=<passcode> short links) from that single field in one call. An explicit
native_meeting_id always wins over the URL and does NOT get the passcode auto-attached, so this
does NOT pre-resolve via POST /meetings + a separate native_meeting_id (that two-step flow
silently drops the passcode -- confirmed via GET /meetings/{id}: Teams redirected the bot to the
Microsoft sign-in page instead of an anonymous pre-join, and no lobby prompt was ever shown to the
host). Passing the full URL straight through to POST /bots is both simpler and the only path
that's actually documented to carry the passcode.

transcribe_enabled=false: this project doesn't use Vexa's built-in (paid) STT. The bot joins and
records audio only; the audio gets downloaded afterward (vexa-get-recording) into ./recordings/.
"""

from __future__ import annotations

import sys

from ..vexa.api_client import VexaClient
from ..core.exceptions import VexaAPIError
from ..core.settings import Settings

_URL_PREFIXES = ("http://", "https://")


def main() -> None:
    if len(sys.argv) < 2:
        print('Usage: vexa-send-bot "<full-teams-join-url>" (or a known native_meeting_id)', file=sys.stderr)
        sys.exit(1)
    target = sys.argv[1]

    settings = Settings.load()
    client = VexaClient.from_settings(settings)

    try:
        if target.startswith(_URL_PREFIXES):
            result = client.dispatch_bot(target)
        else:
            print(
                "WARNING: passing a bare id skips Vexa's URL parsing entirely -- no passcode can be\n"
                "extracted this way, and this can dispatch the bot to a wrong/malformed join URL for\n"
                "Teams. Prefer passing the full join URL instead.",
                file=sys.stderr,
            )
            result = client.dispatch_bot_by_native_id(settings.vexa_platform, target)
    except VexaAPIError as exc:
        print(exc, file=sys.stderr)
        if exc.response_body:
            print(exc.response_body, file=sys.stderr)
        print(
            "Bot dispatch failed. A 422 here means the URL wasn't recognized, or platform/meeting_url\n"
            "disagreed -- see docs.vexa.ai/how-to/send-a-bot.",
            file=sys.stderr,
        )
        sys.exit(1)

    print(result.raw)
    print()
    print(f"Bot dispatched to meeting: {result.platform}/{result.native_meeting_id} (record-only, no Vexa STT)")
    print(f"Save this id -- you'll need it for vexa-stop-bot: {result.native_meeting_id}")
    print("When the meeting ends, run: vexa-list-recordings")


if __name__ == "__main__":
    main()

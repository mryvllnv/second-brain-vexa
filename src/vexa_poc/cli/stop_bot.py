"""
Stop the Vexa bot for a given meeting.

Usage: vexa-stop-bot <native_meeting_id>
"""

from __future__ import annotations

import sys

from ..vexa.api_client import VexaClient
from ..core.exceptions import VexaAPIError
from ..core.settings import Settings


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: vexa-stop-bot <native_meeting_id>", file=sys.stderr)
        sys.exit(1)
    native_meeting_id = sys.argv[1]

    settings = Settings.load()
    client = VexaClient.from_settings(settings)

    try:
        client.stop_bot(settings.vexa_platform, native_meeting_id)
    except VexaAPIError as exc:
        print(exc, file=sys.stderr)
        if exc.response_body:
            print(exc.response_body, file=sys.stderr)
        sys.exit(1)

    print(f"Stop request sent for meeting: {native_meeting_id}")


if __name__ == "__main__":
    main()

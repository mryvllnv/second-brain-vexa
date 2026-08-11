"""
List recordings known to the Vexa stack (id, status, associated meeting).

Usage: vexa-list-recordings

Use the printed "id" as the <recording_id> argument to vexa-get-recording.
"""

from __future__ import annotations

import sys

from ..vexa.api_client import VexaClient
from ..core.exceptions import VexaAPIError
from ..core.settings import Settings


def main() -> None:
    settings = Settings.load()
    client = VexaClient.from_settings(settings)

    try:
        rows = client.list_recordings()
    except VexaAPIError as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)

    if not rows:
        print("(no recordings yet)")
        return

    for r in rows:
        print(f"id={r.id}  status={r.status}  meeting={r.meeting_id}")


if __name__ == "__main__":
    main()

"""
Register a meeting with Vexa ahead of time -- planning only, NO auto-join.

Usage:
    vexa-plan-meeting "<full-teams-join-url>" "<scheduled_at ISO-8601 UTC>" ["<title>"] ["<leave_after_silence_minutes>"]

    scheduled_at example: 2026-08-07T15:00:00Z
    leave_after_silence_minutes: optional override for automatic_leave.max_time_left_alone
        (default deployment behavior is 10 minutes of no remote mic audio before the bot leaves on
        its own -- pass e.g. "1" here for faster testing instead of waiting the full 10 minutes)

auto_join is explicitly False here: dispatch is not Vexa's own background sweep's job -- that path
has repeatedly resolved recording_enabled/transcribe_enabled wrong regardless of deployment env
settings (see VexaClient's module docstring). Actual dispatch happens through the Slack workflow
(MeetingWorkflow.dispatch_meeting_request, triggered by a Slack "send Vexa?" button), which calls
POST /bots directly. This command's job is just to register the meeting (link + time) so that
workflow's poller has something to find and prompt about.

Prefer a form over hand-converting timezones? Use `python -m vexa_poc.web.planner_ui` instead -- it
takes your local time and does the UTC conversion for you.
"""

from __future__ import annotations

import sys

from ..vexa.api_client import VexaClient
from ..core.exceptions import VexaAPIError
from ..core.settings import Settings


def main() -> None:
    if len(sys.argv) < 3:
        print(
            'Usage: vexa-plan-meeting "<full-teams-join-url>" "<scheduled_at ISO-8601 UTC>" '
            '["<title>"] ["<leave_after_silence_minutes>"]',
            file=sys.stderr,
        )
        sys.exit(1)

    meeting_url = sys.argv[1]
    scheduled_at = sys.argv[2]
    title = sys.argv[3] if len(sys.argv) > 3 and sys.argv[3] else None
    silence_minutes = float(sys.argv[4]) if len(sys.argv) > 4 and sys.argv[4] else None

    settings = Settings.load()
    client = VexaClient.from_settings(settings)

    try:
        meeting = client.plan_meeting(meeting_url, scheduled_at, title=title, leave_after_silence_minutes=silence_minutes)
    except VexaAPIError as exc:
        print(exc, file=sys.stderr)
        if exc.response_body:
            print(exc.response_body, file=sys.stderr)
        print("Planning failed. See response above.", file=sys.stderr)
        sys.exit(1)

    print(meeting.raw)
    print()
    print(f"Meeting registered for {scheduled_at} (UTC) -- no auto-join.")
    print("The Slack workflow will prompt to send Vexa closer to start time.")
    print("Check status any time: vexa-list-recordings, or GET /meetings via VexaClient.list_meetings()")


if __name__ == "__main__":
    main()

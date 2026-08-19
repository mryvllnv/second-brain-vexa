"""
Teams meeting bot -- entry point for the manual-recording meeting pipeline (module kept as
`bot.py`/function `main()` for pyproject.toml's `teams-meeting-pipeline` entry point, even though
there's no command-driven "bot" surface left -- see below).

No more command polling. Earlier versions of this file polled the Teams channel for text replies
(`yes`/`no`/`stop`/`retry`/`plan`/`queue`/...) because Vexa dispatch needed a human to approve
sending a bot into a meeting. That's gone now: capture is just the organizer clicking Record in
the Teams meeting UI -- there's nothing left for a person to reply to. This process's only job is
to run TeamsMeetingWorkflow.check_finished_meetings_once() on a timer and post whatever summaries
it produces.

One-time setup this assumes has already been done (not automated here):
  1. An Azure AD app registration (Application permissions, ALL need admin consent):
     - ChannelMessage.Send, Channel.ReadBasic.All, Team.ReadBasic.All -- post summaries into
       Teams. (ChannelMessage.Read.All is no longer needed -- nothing reads channel messages.)
     - Calendars.Read, OnlineMeetings.Read.All, OnlineMeetingRecording.Read.All -- find finished
       meetings and pull their recording. Teams' own native transcription is deliberately not
       used (transcription always runs through this project's own ASR), so
       OnlineMeetingTranscript.Read.All is NOT needed. See hermes/graph_meetings.py's module
       docstring for why each permission specifically.
  2. TEAMS_GRAPH_TENANT_ID/CLIENT_ID/CLIENT_SECRET, TEAMS_TEAM_ID/CHANNEL_ID (where summaries get
     posted), TEAMS_ORGANIZER_USER_ID (whose calendar/meetings to watch -- the person who'll
     actually click Record) in config/.env.

Run it:

    python -m teams_pipeline.teams.bot
"""

from __future__ import annotations

import asyncio

from ..core.settings import Settings
from ..hermes.graph_meetings import GraphMeetingsClient
from ..hermes.store import ProcessedMeetingsStore
from .graph_client import TeamsGraphClient
from .workflow import TeamsMeetingWorkflow


class TeamsBot:
    def __init__(self, settings: Settings, workflow: TeamsMeetingWorkflow):
        self.settings = settings
        self.workflow = workflow

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> "TeamsBot":
        settings = settings or Settings.load(require_teams=True)
        graph = TeamsGraphClient(
            settings.teams_graph_tenant_id, settings.teams_graph_client_id, settings.teams_graph_client_secret,
            settings.teams_team_id, settings.teams_channel_id,
        )
        meetings = GraphMeetingsClient(
            settings.teams_graph_tenant_id, settings.teams_graph_client_id, settings.teams_graph_client_secret,
            settings.teams_organizer_user_id,
        )
        processed = ProcessedMeetingsStore(settings.teams_processed_meetings_path)
        workflow = TeamsMeetingWorkflow(settings, graph, meetings, processed)
        return cls(settings, workflow)

    async def run_forever(self) -> None:
        print(
            f"[teams_bot] starting -- interval={self.settings.teams_meeting_poll_interval_seconds}s, "
            f"lookback={self.settings.teams_meeting_lookback_hours}h, "
            f"organizer={self.settings.teams_organizer_user_id}, "
            f"team={self.settings.teams_team_id}, channel={self.settings.teams_channel_id}, Ctrl+C to stop"
        )
        while True:
            try:
                await self.workflow.check_finished_meetings_once()
            except Exception as exc:  # noqa: BLE001 -- one bad tick must not kill the loop
                print(f"[teams_bot] tick FAILED (will retry next interval): {exc!r}")
            await asyncio.sleep(self.settings.teams_meeting_poll_interval_seconds)


def main() -> None:
    asyncio.run(TeamsBot.from_settings().run_forever())


if __name__ == "__main__":
    main()

"""
Settings -- the one place every piece of configuration this project reads gets loaded from.

Every other module takes a Settings instance (constructor injection) instead of reading
os.environ itself -- that's what makes the rest of this package unit-testable without real
environment variables, and keeps every environment variable this project understands
documented in exactly one place instead of scattered across a dozen files.

Vexa/Slack-specific fields (vexa_api_base, slack_bot_token, watch_state_path, webhook_*, etc.)
were removed entirely -- this project is the Teams manual-recording pipeline only now. Capture is
the organizer clicking Record in the Teams meeting UI themselves; there is no bot to dispatch, no
Slack surface, nothing left that needs a Vexa credential.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# src/vexa_poc/core/settings.py -> src/vexa_poc/core -> src/vexa_poc -> src -> repo root
REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_ENV_PATH = REPO_ROOT / "config" / ".env"
DEFAULT_TEAMS_PROCESSED_MEETINGS_PATH = REPO_ROOT / "config" / "teams_processed_meetings.json"


class MissingSettingError(RuntimeError):
    """A required environment variable was not set."""


@dataclass(frozen=True)
class Settings:
    # Teams meeting pipeline -- manual-recording capture model: the organizer clicks Record in
    # the Teams meeting UI themselves. This process's job is (1) post summaries into a Teams
    # channel and (2) poll Microsoft Graph for meetings that have ended and pull their recording
    # -- both plain outbound Graph app-only calls, no public endpoint needed.
    #
    # teams_graph_tenant_id/client_id/client_secret: the Azure AD app registration's values
    # (Application permissions, all admin-consented: ChannelMessage.Send, Channel.ReadBasic.All,
    # Team.ReadBasic.All for posting; Calendars.Read, OnlineMeetings.Read.All,
    # OnlineMeetingRecording.Read.All for finding meetings and pulling their recording -- see
    # teams/graph_meetings.py's module docstring for why each one. Teams' own native transcription
    # is not used (OnlineMeetingTranscript.Read.All is NOT needed) -- transcription always runs
    # through this project's own ASR, via teams/hermes_pipeline.py's transcribe_fn.
    #
    # teams_team_id/teams_channel_id: the specific Team + Channel summaries get posted into --
    # found in the channel's "Get link to channel" URL (groupId=... and the channel id segment).
    # teams_organizer_user_id: whose calendar/onlineMeetings to poll -- the person who'll actually
    # click Record (a user id or userPrincipalName/email; onlineMeetings/recordings are
    # user-scoped resources even under app-only auth, so this can't be left tenant-wide).
    teams_graph_tenant_id: str | None = None
    teams_graph_client_id: str | None = None
    teams_graph_client_secret: str | None = None
    teams_team_id: str | None = None
    teams_channel_id: str | None = None
    teams_organizer_user_id: str | None = None

    # How far back check_finished_meetings_once() looks on the organizer's calendar each tick, and
    # how often it ticks. Graph can take a few minutes after a meeting ends to finish producing a
    # recording -- a meeting that comes back "nothing yet" just gets retried next tick, up until
    # it falls outside this lookback window.
    teams_meeting_lookback_hours: float = 6.0
    teams_meeting_poll_interval_seconds: int = 300
    teams_processed_meetings_path: Path | None = None

    @classmethod
    def load(cls, env_path: Path | None = None, *, require_teams: bool = False) -> "Settings":
        """Load settings from a `.env` file (defaults to config/.env at the repo root) plus the
        real environment (which always wins over the file, same as python-dotenv's default).
        require_teams=True additionally enforces that the Teams/Graph credentials are present."""
        load_dotenv(env_path or DEFAULT_ENV_PATH)

        def env(key: str, default: str | None = None) -> str | None:
            return os.environ.get(key, default)

        settings = cls(
            teams_graph_tenant_id=env("TEAMS_GRAPH_TENANT_ID"),
            teams_graph_client_id=env("TEAMS_GRAPH_CLIENT_ID"),
            teams_graph_client_secret=env("TEAMS_GRAPH_CLIENT_SECRET"),
            teams_team_id=env("TEAMS_TEAM_ID"),
            teams_channel_id=env("TEAMS_CHANNEL_ID"),
            teams_organizer_user_id=env("TEAMS_ORGANIZER_USER_ID"),
            teams_meeting_lookback_hours=float(env("TEAMS_MEETING_LOOKBACK_HOURS", "6")),
            teams_meeting_poll_interval_seconds=int(env("TEAMS_MEETING_POLL_INTERVAL_SECONDS", "300")),
            teams_processed_meetings_path=Path(
                env("TEAMS_PROCESSED_MEETINGS_PATH", str(DEFAULT_TEAMS_PROCESSED_MEETINGS_PATH))
            ),
        )
        if require_teams:
            missing = [
                name
                for name, value in (
                    ("TEAMS_GRAPH_TENANT_ID", settings.teams_graph_tenant_id),
                    ("TEAMS_GRAPH_CLIENT_ID", settings.teams_graph_client_id),
                    ("TEAMS_GRAPH_CLIENT_SECRET", settings.teams_graph_client_secret),
                    ("TEAMS_TEAM_ID", settings.teams_team_id),
                    ("TEAMS_CHANNEL_ID", settings.teams_channel_id),
                    ("TEAMS_ORGANIZER_USER_ID", settings.teams_organizer_user_id),
                )
                if not value
            ]
            if missing:
                raise MissingSettingError(f"Missing required environment variable(s): {', '.join(missing)}")
        return settings

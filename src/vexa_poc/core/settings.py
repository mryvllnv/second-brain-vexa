"""
Settings -- the one place every piece of configuration this project reads gets loaded from.

Every other module takes a Settings instance (constructor injection) instead of reading
os.environ itself -- that's what makes the rest of this package unit-testable without real
environment variables, and keeps every environment variable this project understands
documented in exactly one place instead of scattered across a dozen files.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# src/vexa_poc/core/settings.py -> src/vexa_poc/core -> src/vexa_poc -> src -> repo root
REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_ENV_PATH = REPO_ROOT / "config" / ".env"
DEFAULT_WATCH_STATE_PATH = REPO_ROOT / "config" / "vexa_watch_state.json"


class MissingSettingError(RuntimeError):
    """A required environment variable was not set."""


@dataclass(frozen=True)
class Settings:
    # Vexa self-host stack
    vexa_api_base: str
    vexa_api_key: str
    vexa_platform: str = "teams"
    vexa_bot_name: str = "Vexa"
    # Whether dispatched bots request transcription (see VexaClient.dispatch_bot). Requires the
    # Vexa deployment to actually have a transcription backend configured (TRANSCRIPTION_SERVICE_URL
    # / TRANSCRIPTION_SERVICE_TOKEN on the Vexa side, e.g. deploy/transcription) -- otherwise
    # POST /bots 503s. Default True now that this project fetches + saves transcripts.
    transcribe_enabled: bool = True
    # How many minutes of silence (no one talking) Vexa's own bot will tolerate before leaving on
    # its own (POST /bots' automatic_leave.max_time_left_alone). Confirmed via real testing (not
    # this project's earlier, wrong theory) that Vexa's own eviction detection and this silence
    # timeout run independently and both work fine together -- 10 matches Vexa's own deployment-
    # side default (BOT_ALONE_SILENCE_WINDOW_MS=600000ms, see Configuration docs) so setting it
    # explicitly here just makes that default visible/tunable per dispatch, it doesn't change it.
    bot_silence_leave_minutes: float = 10.0

    # Local directories
    transcript_dir: Path = Path("./transcripts")
    recording_dir: Path = Path("./recordings")

    # Slack meeting-reminder workflow (optional -- only needed by meeting_workflow/slack_app)
    slack_bot_token: str | None = None
    slack_app_token: str | None = None
    slack_meeting_channel: str | None = None
    meeting_prompt_lead_minutes: int = 5
    meeting_prompt_interval_seconds: int = 60
    stale_meeting_cleanup_hours: float = 24.0
    # Shared timeout for MeetingWorkflow's two "the bot lifecycle is stuck" safety nets: a bot
    # stuck pre-active (never admitted) and a bot stuck in "stopping" (Vexa never confirms it
    # actually left -- e.g. a host removing it directly from the meeting UI instead of Stop-bot).
    stuck_admission_timeout_minutes: float = 3.0

    # Optional webhook receiver
    webhook_port: int = 8788
    webhook_path: str = "/webhooks/vexa"
    webhook_public_url: str | None = None
    webhook_secret: str | None = None

    # Microsoft Graph calendar change-notification webhook (automatic Teams meeting planning) --
    # see graph_calendar_webhook.py and docs/microsoft-graph-calendar-webhook-setup.md.
    graph_tenant_id: str | None = None
    graph_client_id: str | None = None
    graph_client_secret: str | None = None
    graph_client_state: str | None = None
    graph_webhook_port: int = 8789
    graph_webhook_path: str = "/webhooks/graph-calendar"
    graph_webhook_public_url: str | None = None
    # Comma-separated user emails whose calendars get a subscription each -- see the setup doc's
    # note on why application permissions don't auto-cover "everyone": each calendar needs its own
    # explicit subscription regardless of how broad the underlying Calendars.Read grant is.
    graph_watched_calendars: tuple[str, ...] = ()

    # Shared state file (fcntl-locked), used by meeting_workflow/slack_app/webhook_server
    watch_state_path: Path = DEFAULT_WATCH_STATE_PATH

    @classmethod
    def load(cls, env_path: Path | None = None, *, require_slack: bool = False) -> "Settings":
        """Load settings from a `.env` file (defaults to config/.env at the repo root) plus the
        real environment (which always wins over the file, same as python-dotenv's default).
        require_slack=True additionally enforces that the Slack credentials are present -- set
        this in entry points that actually need Slack (meeting_workflow, slack_app), not in the
        plain API CLI tools, which have no use for it."""
        load_dotenv(env_path or DEFAULT_ENV_PATH)

        def env(key: str, default: str | None = None) -> str | None:
            return os.environ.get(key, default)

        def required(key: str) -> str:
            value = env(key)
            if not value:
                raise MissingSettingError(
                    f"Missing required environment variable: {key} (see config/.env.example)"
                )
            return value

        def env_bool(key: str, default: bool) -> bool:
            value = env(key)
            if value is None:
                return default
            return value.strip().lower() in ("1", "true", "yes", "on")

        settings = cls(
            vexa_api_base=required("VEXA_API_BASE").rstrip("/"),
            vexa_api_key=required("VEXA_API_KEY"),
            vexa_platform=env("VEXA_PLATFORM", "teams"),
            vexa_bot_name=env("VEXA_BOT_NAME", "Vexa"),
            transcribe_enabled=env_bool("TRANSCRIBE_ENABLED", True),
            bot_silence_leave_minutes=float(env("BOT_SILENCE_LEAVE_MINUTES", "10")),
            transcript_dir=Path(env("TRANSCRIPT_DIR", "./transcripts")),
            recording_dir=Path(env("RECORDING_DIR", "./recordings")),
            slack_bot_token=env("SLACK_BOT_TOKEN"),
            slack_app_token=env("SLACK_APP_TOKEN"),
            slack_meeting_channel=env("SLACK_MEETING_CHANNEL"),
            meeting_prompt_lead_minutes=int(env("MEETING_PROMPT_LEAD_MINUTES", "5")),
            meeting_prompt_interval_seconds=int(env("MEETING_PROMPT_INTERVAL_SECONDS", "60")),
            stale_meeting_cleanup_hours=float(env("STALE_MEETING_CLEANUP_HOURS", "24")),
            stuck_admission_timeout_minutes=float(env("STUCK_ADMISSION_TIMEOUT_MINUTES", "3")),
            webhook_port=int(env("WEBHOOK_PORT", "8788")),
            webhook_path=env("WEBHOOK_PATH", "/webhooks/vexa"),
            webhook_public_url=env("WEBHOOK_PUBLIC_URL") or None,
            webhook_secret=env("WEBHOOK_SECRET") or None,
            graph_tenant_id=env("GRAPH_TENANT_ID") or None,
            graph_client_id=env("GRAPH_CLIENT_ID") or None,
            graph_client_secret=env("GRAPH_CLIENT_SECRET") or None,
            graph_client_state=env("GRAPH_CLIENT_STATE") or None,
            graph_webhook_port=int(env("GRAPH_WEBHOOK_PORT", "8789")),
            graph_webhook_path=env("GRAPH_WEBHOOK_PATH", "/webhooks/graph-calendar"),
            graph_webhook_public_url=env("GRAPH_WEBHOOK_PUBLIC_URL") or None,
            graph_watched_calendars=tuple(
                email.strip() for email in (env("GRAPH_WATCHED_CALENDARS", "") or "").split(",") if email.strip()
            ),
            watch_state_path=Path(env("VEXA_WATCH_STATE_PATH", str(DEFAULT_WATCH_STATE_PATH))),
        )
        if require_slack:
            missing = [
                name
                for name, value in (
                    ("SLACK_BOT_TOKEN", settings.slack_bot_token),
                    ("SLACK_APP_TOKEN", settings.slack_app_token),
                    ("SLACK_MEETING_CHANNEL", settings.slack_meeting_channel),
                )
                if not value
            ]
            if missing:
                raise MissingSettingError(f"Missing required environment variable(s): {', '.join(missing)}")
        return settings

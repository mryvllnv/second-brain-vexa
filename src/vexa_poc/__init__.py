"""
vexa_poc -- a self-hosted Vexa meeting-bot Slack integration.

Plans Teams meetings ahead of time, asks in Slack before sending a Vexa bot to record one,
tracks it while it runs, and confirms the finished recording once the meeting ends. See the
top-level README.md for setup/usage and docs/architecture.md + docs/use-cases.md for the full
design history and behavioral spec.

Package layout:
    settings        Settings -- one place all configuration is loaded from (config/.env)
    exceptions      VexaAPIError
    models          Meeting / Recording / BotDispatchResult / MeetingOutcome dataclasses
    api_client      VexaClient -- the OOP REST client for the self-hosted Vexa API
    watch_state     WatchStateStore -- the shared, file-locked "who's being watched" state
    recordings      RecordingDownloader -- fetch + save a finished recording locally
    slack_cards     MeetingCardFormatter -- builds the Slack message payloads
    meeting_workflow  MeetingWorkflow -- the LangGraph poller (prompt/dispatch/outcome graphs)
    slack_app       SlackMeetingBot -- the Slack Bolt button/mention handlers
    webhook_server  WebhookServer -- optional instant-outcome HTTP receiver
    planner_ui      PlannerUIServer -- the local meeting-planning web UI
    cli             one module per command-line tool (send_bot, stop_bot, plan_meeting, ...)
"""

__version__ = "0.2.0"

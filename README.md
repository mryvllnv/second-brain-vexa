# Vexa Teams Transcript POC

Self-hosted Vexa **meeting bot** for Microsoft Teams — no Vexa agent, no Vexa built-in STT.

- Joins a Teams call on request, records audio only, saves the recording locally.
- A Slack bot is the front end: asks before sending Vexa, reports back once the recording is
  confirmed, lets you stop/retry without leaving Slack.
- A local web UI (`vexa-planner-ui`) covers planning meetings and browsing the queue/recordings.

Installable Python package (`vexa_poc`, `src`-layout), OOP core (`Settings`, `VexaClient`,
`WatchStateStore`, `MeetingWorkflow`, `SlackMeetingBot`, ...), `vexa-*` console-script CLI tools.
See [Repo layout](#repo-layout).

This is step 1 of a larger, mostly-unbuilt pipeline. See [Current scope](#current-scope).

## Current scope

```
Teams meeting → Vexa bot joins/records (audio only, no built-in STT)
              → recording downloaded and confirmed via GET /recordings
              → Slack notified in one continuously-updated message
```

**Implemented:**

- Plan a meeting ahead of time (`vexa-plan-meeting` / `vexa-planner-ui`)
- Slack bot asks for confirmation before start, dispatches on "Yes" (or `@Bot send vexa <id>`)
- Tracks the bot while it runs, with a Stop-bot button
- Reports success/failure with real start/end/duration once it's over
- Downloads the audio to `./recordings/`, automatically (`vexa-watch-recordings`) or by hand
  (`vexa-get-recording`)

Nothing is pushed anywhere beyond your own disk.

**Not built** (see `docs/architecture.md` for the full planned pipeline):

- Pushing recordings to Onyx or any downstream system
- The external transcription/diarization service planned instead of Vexa's paid STT
- Action-item extraction, approval gate, ClickUp write-back
- Vexa's built-in agent / workspace chat (deliberately unused)
- Calendar auto-join (deliberately unused — see below)

## Why Slack-confirmed dispatch, not Vexa's auto-join

Vexa's scheduled-meeting auto-join repeatedly resolved `recording_enabled`/`transcribe_enabled`
wrong, regardless of the plan or the deployment's own `.env`. So:

- Meetings are still *planned* ahead of time (`auto_join=false` always) — just to give the Slack
  workflow a link + time to find.
- Actual dispatch only ever happens one way: a direct `POST /bots` call with
  `transcribe_enabled=false` / `recording_enabled=true` set explicitly (`VexaClient.dispatch_bot`,
  same as `vexa-send-bot`). The one path proven reliable in testing.

## How it behaves

Full spec: `docs/use-cases.md`. Condensed:

- Meeting identification always uses the **platform's native meeting id** (the Teams id), never
  Vexa's internal record id.
- Each meeting gets **one** Slack message for its whole lifecycle: a frozen top-level text (title,
  id, join link, requester, set once at dispatch) plus a colored attachment card below it that
  carries the current status (awaiting decision / sending / stopped / outcome) and the relevant
  action button (Stop while running, Retry on failure).

Six behaviors, covered end-to-end:

1. **Happy path** — plan → Slack prompt → dispatch on "Yes" → recording confirmed in-place.
2. **Retrigger a meeting already in progress/finished** — blocked with a clear reason (mirrors
   Vexa's 409).
3. **Retrigger a failed meeting** — explicitly allowed.
4. **Meeting no longer exists in Teams** — a bot stuck pre-active for over
   `STUCK_ADMISSION_TIMEOUT_MINUTES` (default 3) is force-stopped and reported, with a Retry
   button.
5. **Stop a running bot** — re-checks live status first, so a stale click reports "nothing to
   stop" instead of erroring.
6. **Retry a failed dispatch** — every failure/decline message carries a Retry button.

Safety nets: abandoned planned meetings auto-cancel after `STALE_MEETING_CLEANUP_HOURS` (default
24h); the shared watch-state file is `fcntl.flock`-protected; the planner UI has a live filter box
and a freshness indicator.

## Prerequisites

- Linux host, or a Mac with Docker Desktop, `git`, `make`, Docker engine ≥ v26
- A Teams meeting join URL to test with
- No Vexa STT token needed — transcription is disabled by design
- A Slack app (Socket Mode) — see Setup step 3

## Setup

**1. Install and start self-hosted Vexa** (separate repo):

```bash
curl -fsSL https://get.docker.com | sh
git clone https://github.com/Vexa-ai/vexa.git
cd vexa && make all
```

Prints an API key and URLs — API gateway `http://localhost:18056`, terminal UI
`http://localhost:13000`. A "transcription not configured" warning is expected (this project runs
record-only).

**2. Install this project:**

```bash
cp config/.env.example config/.env
# fill in your Vexa API key, plus SLACK_BOT_TOKEN / SLACK_APP_TOKEN / SLACK_MEETING_CHANNEL
# (see comments in config/.env.example for exact Slack scopes)

python3 -m venv .venv && source .venv/bin/activate
pip install -e .          # installs vexa_poc + all vexa-* console scripts
```

**3. Configure the Slack app** (api.slack.com):

- Enable **Socket Mode**
- Enable **Interactivity & Shortcuts** (for the Yes/No/Stop/Retry buttons)
- Enable **Event Subscriptions** with `app_mentions:read` (for `@Bot send vexa <id>`)
- Invite the bot to `SLACK_MEETING_CHANNEL`

## Running it

### As services (recommended)

```bash
vexa-services install          # install + start all 4 as macOS launchd services
vexa-services restart          # run after every code change — Python doesn't hot-reload
vexa-services logs             # tail all logs (Ctrl+C to stop)
vexa-services status slack-app # target one service
vexa-services stop             # stop all
```

Plists in `deploy/launchd/` hardcode this checkout's path and `.venv` location — edit first if
yours differ. Logs land in `logs/` (git-ignored).

### Manually (two terminals)

```bash
vexa-meeting-workflow   # poller: prompts ~5 min before start, reports outcomes after
vexa-slack-app          # button/mention handlers
```

### Plan a meeting

```bash
vexa-plan-meeting "<full-teams-join-url>" "2026-08-07T15:00:00Z" "Standup"
# or skip the manual UTC conversion:
vexa-planner-ui   # open http://localhost:8787 — link + local date/time, plus a live queue/recordings view
```

~5 minutes before start, the Slack bot posts a card asking whether to send Vexa. **Yes** dispatches
immediately; the same card tracks status and updates in place with the outcome once it ends.

### Optional: instant outcome reporting via webhook

By default, "recording saved" lands within ~60s (poller interval). `vexa-webhook-server` reports
it almost instantly via a Vexa `meeting.completed` POST — strictly additive; the poller keeps
running as fallback. Vexa's own docs flag user webhooks as unproven, so this never trusts the
payload — a delivery just triggers the same `GET /meetings` + `GET /recordings` check, early.

```bash
# fill in WEBHOOK_SECRET (openssl rand -hex 32) and WEBHOOK_PUBLIC_URL in config/.env first —
# if Vexa runs in Docker, use http://host.docker.internal:8788/webhooks/vexa (not localhost)
vexa-webhook-server
```

### Automatic mode (poller-only, no Slack)

```bash
vexa-watch-recordings   # auto-downloads any newly completed recording to ./recordings/
```

Re-enable `auto_join=true` on the plan to skip the Slack confirmation step entirely. Example
crontab (every 5 min):

```
*/5 * * * * cd /path/to/vexa-teams-transcript-poc && .venv/bin/vexa-watch-recordings >> transcripts/watch_recordings.log 2>&1
```

### Manual mode (one-off testing, no planning/Slack)

```bash
vexa-send-bot "<full-teams-join-url>"      # dispatch right now, record-only
vexa-stop-bot "<native_meeting_id>"        # stop it
vexa-list-recordings                       # find the finished recording
vexa-get-recording "<recording_id>"        # download it to ./recordings/
```

## Repo layout

```
pyproject.toml          package def — `pip install -e .` registers vexa_poc + all vexa-* scripts
src/vexa_poc/
  core/                  shared foundations
    settings.py            Settings — loads config/.env + env vars
    exceptions.py           VexaAPIError, MissingSettingError
    models.py                Meeting / Recording / BotDispatchResult / MeetingOutcome
    watch_state.py           WatchStateStore — shared, file-locked state
  vexa/                  Vexa REST API integration
    api_client.py           VexaClient
    recordings.py            RecordingDownloader
  slack/                 Slack-facing pieces
    cards.py                 MeetingCardFormatter — builds the evolving message/card
    bot.py                    SlackMeetingBot — button + @mention handlers
  workflow/
    meeting_workflow.py      MeetingWorkflow — LangGraph graphs, run_forever()
  web/                   stdlib-only HTTP servers
    webhook_server.py       WebhookServer — optional instant-outcome receiver
    planner_ui.py            PlannerUIServer — local planning/queue UI
  cli/                   console-script entry points (send-bot, stop-bot, list-recordings,
                          get-recording, plan-meeting, watch-recordings, services)
deploy/launchd/         macOS launchd service definitions
docs/
  architecture.md         planned end-to-end pipeline, decisions, open questions
  use-cases.md             full behavioral spec of the Slack workflow
config/.env.example     every environment variable, documented inline
recordings/, transcripts/, logs/   generated at runtime, git-ignored
```

## Notes

- Platform is `teams`, not `google_meet` — confirm the `native_meeting_id` format in Vexa's docs
  (https://docs.vexa.ai/api/meetings), since the quickstart example there uses Google Meet.
- Never uses Vexa's built-in agent/chat or built-in transcription — see `docs/architecture.md`.

## Reference

- Vexa quickstart: https://docs.vexa.ai/quickstart
- Vexa meetings API: https://docs.vexa.ai/api/meetings
- Vexa self-host deployment: https://docs.vexa.ai/deployment
- `docs/architecture.md` — planned pipeline beyond this repo's current scope
- `docs/use-cases.md` — full behavioral spec of the Slack workflow

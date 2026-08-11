# Vexa Teams Transcript POC

A self-hosted Vexa **meeting bot** (no Vexa agent, no Vexa built-in STT) that joins a Microsoft
Teams call on request, records audio only, and saves the finished recording locally. A Slack bot
is the front end: it asks before sending Vexa to a planned meeting, reports back once the
recording is confirmed, and lets you stop/retry a bot without leaving Slack. A small local web UI
(`vexa-planner-ui`) covers planning meetings and browsing the queue/recordings.

Built as an installable Python package (`vexa_poc`, `src`-layout) with a small object-oriented
core (`Settings`, `VexaClient`, `WatchStateStore`, `MeetingWorkflow`, `SlackMeetingBot`, ...) and a
set of `vexa-*` console-script CLI tools — see [Repo layout](#repo-layout) below.

This is step 1 of a larger, mostly-unbuilt pipeline — see [Current scope](#current-scope) below
for exactly where this repo's guarantees stop.

## Current scope

**What's actually implemented and working:**

```
Teams meeting → Vexa bot joins/records (audio only, no built-in STT)
              → recording downloaded and confirmed via GET /recordings
              → Slack notified in one continuously-updated message
```

Concretely: a meeting is planned ahead of time (`vexa-plan-meeting` / `vexa-planner-ui`), a Slack
bot asks for confirmation shortly before it starts, dispatches Vexa on a "Yes" click (or a
`@Bot send vexa <id>` mention), tracks it while it runs (with a Stop-bot button), and reports
success/failure with real start/end/duration once it's over. The audio itself gets downloaded to
`./recordings/` either automatically (`vexa-watch-recordings` on a schedule) or by hand
(`vexa-get-recording`). That's the entire current scope — nothing is pushed anywhere beyond your
own disk.

**Explicitly not built** (see `docs/architecture.md` for the full planned pipeline and open
questions):

- Pushing recordings to Onyx, or any other downstream system
- The external transcription/diarization microservice this project intends to use instead of
  Vexa's own (paid) STT
- Action-item extraction, an approval gate, or ClickUp write-back
- Vexa's built-in agent / workspace chat feature (deliberately unused)
- Calendar auto-join (Vexa's own scheduled-meeting sweep is deliberately never used for
  dispatch — see "Why Slack-confirmed dispatch" below)

## Why Slack-confirmed dispatch, not Vexa's own auto-join sweep

Vexa's own scheduled-meeting auto-join repeatedly resolved `recording_enabled`/
`transcribe_enabled` wrong regardless of what was set on the plan or the deployment's own `.env`
(observed `recording_enabled=false`/`transcribe_enabled=true` on a swept meeting despite explicit
overrides). So meetings are still *planned* ahead of time with Vexa (`auto_join=false` always) just
to give the Slack workflow a link + time to find — actual dispatch only ever happens through one
path: a direct `POST /bots` call with `transcribe_enabled=false`/`recording_enabled=true` set
explicitly (`VexaClient.dispatch_bot`), the same thing `vexa-send-bot` does manually. This is the
one dispatch path proven reliable throughout this project's testing.

## How it behaves (condensed from `docs/use-cases.md`)

All meeting identification anywhere in Slack or the planner UI uses the **platform's own native
meeting id** (the Teams id) — never Vexa's internal record id — shown wrapped in backticks so
Slack's auto-linker doesn't mangle long numeric ids.

Each meeting gets exactly **one** Slack message for its whole lifecycle. The top-level text is set
once, at dispatch time, to the durable facts (title, id, join link, requester) and never edited
again; a colored attachment card below it (green/red/amber) carries the current status — awaiting
a decision, sending, stopped, or the final recording outcome (with real started/ended/duration
pulled from Vexa's own `status_transition` log) — plus whatever action button applies right now
(Stop bot while running, Retry on any failure). Every button click gives instant feedback and is
attributed to whoever clicked it.

Six behaviors are covered end-to-end (full detail in `docs/use-cases.md`):

1. **Happy path** — plan → Slack prompt → dispatch on "Yes" → recording confirmed in-thread.
2. **Retriggering a meeting already in progress or finished** is blocked with a clear reason
   (mirrors Vexa's own 409 on `POST /bots`).
3. **Retriggering a failed meeting** is explicitly allowed — a failure is exactly when retrying
   makes sense.
4. **A meeting that no longer exists in Teams** doesn't hang forever — a bot stuck in a
   pre-active status for more than `STUCK_ADMISSION_TIMEOUT_MINUTES` (default 3) is force-stopped
   and reported, with a Retry button.
5. **Stopping a running bot** — from the Slack card's Stop-bot button or the planner UI's queue —
   re-checks live status first so a stale click reports "nothing to stop" instead of erroring.
6. **Retrying a failed dispatch** — every failure/decline message carries a Retry button instead
   of requiring the typed `@mention` command.

Plus a few standing safety nets: abandoned planned meetings auto-cancel after
`STALE_MEETING_CLEANUP_HOURS` (default 24h), the shared watch-state file is protected against
concurrent-write races (`fcntl.flock`), and the planner UI has a live filter box plus a
freshness/staleness indicator on its auto-refreshing panels.

## Prerequisites

- Linux host, or a Mac with Docker Desktop, `git`, `make`, Docker engine ≥ v26
- A Teams meeting join URL to test with
- No Vexa STT token needed — transcription is disabled on the Vexa side by design
- A Slack app (Socket Mode) for the confirmation workflow — see step 2 below

## Setup

1. Install and start the self-hosted Vexa stack (a separate repo, not included here):

   ```bash
   curl -fsSL https://get.docker.com | sh
   git clone https://github.com/Vexa-ai/vexa.git
   cd vexa && make all
   ```

   This prints an API key and URLs — API gateway at `http://localhost:18056`, terminal UI at
   `http://localhost:13000`. A warning that transcription isn't configured is expected: this
   project runs bots record-only. (Vexa does support pointing at your own self-hosted STT/model
   instead of a vendor key if you ever want transcription — see `docs/architecture.md` and
   Vexa's own `/deployment#transcription` docs — but that's not used here.)

2. Copy `config/.env.example` in *this* repo to `config/.env` and fill in your Vexa API key, plus
   `SLACK_BOT_TOKEN` / `SLACK_APP_TOKEN` / `SLACK_MEETING_CHANNEL` (see comments in the file for
   exact scopes needed):

   ```bash
   cp config/.env.example config/.env
   python3 -m venv .venv && source .venv/bin/activate
   pip install -e .          # installs the vexa_poc package + all vexa-* console scripts
   ```

   (`pip install -r requirements.txt` still works too, if you'd rather not install the package
   itself — but then use `python -m vexa_poc.<module>` instead of the `vexa-*` commands below.)

3. In your Slack app's settings (api.slack.com): enable **Socket Mode**, enable **Interactivity &
   Shortcuts** (needed for the Yes/No/Stop/Retry buttons), and enable **Event Subscriptions** with
   the `app_mentions:read` bot scope (needed for the `@Bot send vexa <id>` retrigger command).
   Invite the bot to `SLACK_MEETING_CHANNEL`.

## Running it

### As services (recommended)

```bash
vexa-services install          # installs + starts meeting-workflow, slack-app,
                                # planner-ui, and webhook-server as macOS launchd services
vexa-services restart          # run this after every code change -- Python doesn't hot-reload,
                                # and running stale code after an edit was the cause of several
                                # "I fixed it but it's still broken" moments in this project's
                                # history
vexa-services logs             # tail all four logs (Ctrl+C to stop)
vexa-services status slack-app # target just one service
vexa-services stop             # stop all four
```

The plists in `deploy/launchd/` hardcode this checkout's path and `.venv` location — edit them
first if yours differ. Logs land in `logs/` (git-ignored).

### Manually (two terminals, for quick local testing)

```bash
vexa-meeting-workflow   # the poller: prompts ~5 min before start, reports outcomes after
vexa-slack-app          # the button/mention handlers
```

### Planning a meeting

```bash
vexa-plan-meeting "<full-teams-join-url>" "2026-08-07T15:00:00Z" "Standup"
# ...or skip the manual UTC conversion:
vexa-planner-ui
# then open http://localhost:8787 -- paste the link, pick a local date/time, submit. This page
# also shows the live meeting queue and recordings table, each with a client-side filter box.
```

~5 minutes before the meeting starts, the Slack bot posts a card asking whether to send Vexa.
Clicking **Yes** dispatches it immediately; the same card then tracks the bot's status and, once
the meeting ends, updates in place with the recording outcome. See "How it behaves" above.

### Optional: instant outcome reporting via webhook

By default, the "recording saved" update lands within ~60s of the meeting ending (however often
the poller ticks). `vexa-webhook-server` (`vexa_poc.web.webhook_server.WebhookServer`) reports it
almost instantly instead, by having Vexa POST to a small local receiver on `meeting.completed` —
but it's strictly additive, since Vexa's own docs flag user webhooks as unproven against a real
receiver; the poller keeps running as the fallback regardless. Skip this entirely if you don't
want to deal with an unproven feature.

```bash
# fill in WEBHOOK_SECRET (openssl rand -hex 32) and WEBHOOK_PUBLIC_URL in config/.env first --
# if Vexa runs in Docker, "localhost" from inside its containers is NOT this host's localhost; on
# macOS/Windows Docker Desktop use http://host.docker.internal:8788/webhooks/vexa
vexa-webhook-server
```

It never trusts the webhook payload's own claims about the outcome — a delivery just triggers the
same verified `GET /meetings` + `GET /recordings` check the poller does, early.

### Automatic mode (poller-only, no Slack)

Skip the Slack confirmation step entirely by re-enabling `auto_join=true` on the plan (it defaults
to `false` specifically so the Slack-confirmed flow owns dispatch) and just downloading finished
recordings on a schedule:

```bash
vexa-watch-recordings   # auto-downloads any newly completed recording to ./recordings/
```

```
# example crontab entry, every 5 minutes:
*/5 * * * * cd /path/to/vexa-teams-transcript-poc && .venv/bin/vexa-watch-recordings >> transcripts/watch_recordings.log 2>&1
```

### Manual mode (one-off testing, no planning/Slack at all)

```bash
vexa-send-bot "<full-teams-join-url>"      # dispatch right now, record-only
vexa-stop-bot "<native_meeting_id>"        # stop it
vexa-list-recordings                       # find the finished recording
vexa-get-recording "<recording_id>"        # download it to ./recordings/
```

## Repo layout

```
pyproject.toml         src-layout package def -- `pip install -e .` registers the vexa_poc
                        package plus every vexa-* console script listed below
src/vexa_poc/           the installable package -- grouped into subpackages by responsibility
  core/                   foundational building blocks every other subpackage depends on
    settings.py             Settings (frozen dataclass, loads config/.env + env vars)
    exceptions.py            VexaAPIError, MissingSettingError
    models.py                Meeting / Recording / BotDispatchResult / MeetingOutcome dataclasses
    watch_state.py           WatchStateStore -- shared, file-locked state (config/vexa_watch_state.json)
  vexa/                   everything that talks to the self-hosted Vexa REST API
    api_client.py            VexaClient -- the one REST wrapper around the Vexa API
    recordings.py            RecordingDownloader -- fetch + save a recording, dedupe via a ledger
  slack/                  Slack-facing pieces
    cards.py                 MeetingCardFormatter -- builds the single evolving Slack message/card
    bot.py                   SlackMeetingBot -- button + @mention handlers (Slack Bolt, Socket Mode)
  workflow/               orchestration
    meeting_workflow.py      MeetingWorkflow -- LangGraph prompt/dispatch/outcome graphs, run_forever()
  web/                    small stdlib-only HTTP servers
    webhook_server.py        WebhookServer -- optional instant-outcome receiver (additive, see above)
    planner_ui.py            PlannerUIServer -- local web UI for planning meetings + browsing the queue
  cli/                    console-script entry points (vexa-send-bot, vexa-stop-bot,
                           vexa-list-recordings, vexa-get-recording, vexa-plan-meeting,
                           vexa-watch-recordings, vexa-services)
deploy/launchd/        macOS launchd service definitions, invoking the installed console scripts
docs/
  architecture.md        planned end-to-end pipeline, decisions made, open questions
  use-cases.md            full behavioral spec of the Slack workflow (this README's condensed
                           version above links back here for detail)
config/.env.example    every environment variable this repo reads, documented inline
recordings/, transcripts/, logs/   generated at runtime, git-ignored (kept via .gitkeep)
```

## Notes

- Platform is `teams` (not `google_meet`) — confirm the exact `native_meeting_id` format for Teams
  in Vexa's API docs (https://docs.vexa.ai/api/meetings) since the quickstart example there uses
  Google Meet.
- This project intentionally never uses Vexa's built-in agent/workspace chat feature, and never
  uses Vexa's built-in transcription (a paid add-on) — see `docs/architecture.md` for why, and for
  the transcription approach actually planned instead.

## Reference

- Vexa quickstart: https://docs.vexa.ai/quickstart
- Vexa meetings API: https://docs.vexa.ai/api/meetings
- Vexa self-host deployment (transcription, storage, BYO inference): https://docs.vexa.ai/deployment
- `docs/architecture.md` — the full planned pipeline beyond this repo's current scope
- `docs/use-cases.md` — the full behavioral spec of the Slack workflow

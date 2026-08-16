# Plan: Folding the Planner UI Into Slack

The planner UI (`vexa-planner-ui`) was built as a testing/debugging aid — a fast way to plan
meetings and watch status without needing Slack running. For the real implementation, the goal is
no separate UI at all: everyone plans, tracks, and retrieves meetings entirely inside Slack, the
same place the rest of this workflow already lives.

## Feature-by-feature mapping

| Planner UI feature | Slack equivalent | Slack primitive |
|---|---|---|
| Plan-a-meeting form (link, date/time, title, silence minutes) | `/vexa-plan` slash command → modal | `views_open` modal with a `plain_text_input` (link/title), a `datepicker` + `timepicker`, and an optional number input |
| Meeting queue table (status, native id, activity log) | `/vexa-queue` slash command | Block Kit message, one section per meeting; a "View log" button per entry opens the full `status_transition` history in a modal (fetched on click, not eagerly for every row — cheaper than today's UI) |
| Delete a planned meeting | Button next to each `scheduled`/`idle` entry in `/vexa-queue`'s response | `button` action, same guard as today (only offered while still cancelable) |
| Stop a running bot | Already exists (Stop bot button on the dispatch/outcome card) | No change needed |
| Recordings/transcripts table + Download links | Recording + transcript **attached directly to the outcome message** once confirmed | `files_upload_v2`, not a download link — removes the need for any HTTP server at all (see below) |
| Cleanup button | `/vexa-cleanup` slash command — **done** | Posts an ephemeral confirm button (Slack's built-in `confirm` dialog on the button, mirroring today's `onsubmit="return confirm(...)"`) before actually running `run_cleanup()` |
| Live filter box | Optional argument to `/vexa-queue`, e.g. `/vexa-queue standup` | Slash command text arg filters server-side before posting |
| Freshness indicator / auto-refresh | Not needed — a slash command response is fresh at the moment it's requested | — |

## Blocked on: where recordings/transcripts actually end up

Everything below assumes the current scope — recordings/transcripts downloaded and kept locally,
with Slack just being the delivery mechanism for that local file. In the real implementation
they're planned to be processed and sent to Onyx for indexing instead, not kept as a local file
for someone to retrieve. If that's the direction, the "download link vs. Slack upload" choice
below may not be the right frame at all — the Slack-facing result might end up being "here's a
link into Onyx" or "ask the agent about this meeting" rather than a file. See
`docs/architecture.md`'s open questions (downstream delivery target, who owns transcription, which
agent) — worth resolving those before building the recording/transcript half of this plan. The
plan/queue/cancel/cleanup slash commands below don't depend on that outcome and can move first.

## The one real design decision: how recordings/transcripts get delivered

Today the planner UI exposes `/download` and `/download_transcript` as HTTP endpoints backed by a
running web server. Two ways to remove that dependency entirely:

**Option A — attach directly to the Slack message (recommended).** When a meeting's outcome is
confirmed successful, upload the transcript `.txt` (small, always) and the recording audio file
(larger, but Slack's per-file limits are generous on paid plans) straight onto that same outcome
message via `files_upload_v2`, instead of posting a link. No server needed at all — the file lives
in Slack like any other shared file, downloadable by anyone in the channel.

- Pro: zero infrastructure beyond what's already running (`MeetingWorkflow`'s poller).
- Con: uploads happen for every meeting whether or not anyone actually wants the file, using
  Slack's storage/bandwidth each time.

**Option B — upload on demand.** Keep files local (as today) and add a slash command,
`/vexa-recordings [filter]`, that lists recent meetings and offers a button per row — clicking it
triggers the upload at that point instead of automatically.

- Pro: no wasted uploads for meetings nobody revisits.
- Con: slightly more friction (an extra click before getting the file), and still needs
  `RecordingDownloader`/`TranscriptDownloader` to have already fetched the file locally first (that
  part doesn't change either way).

Recommend starting with **Option A** for transcripts (small, everyone probably wants them) and
**Option B** for recordings (larger, not everyone needs every audio file) — a hybrid, not an
all-or-nothing choice.

## New Slack surface needed

- `/vexa-plan` — opens the planning modal (replaces the form).
- `/vexa-queue [filter]` — posts the current meeting queue with per-meeting "View log" and
  "Cancel"/"Stop" buttons (replaces the queue table).
- `/vexa-recordings [filter]` — posts recent recordings with an upload-on-click button (if Option B
  is chosen for recordings).
- `/vexa-cleanup` — confirm-gated cleanup (replaces the cleanup button).
- Everything else (Yes/No prompt, Stop bot, Retry, `@Bot send vexa <id>`) is unchanged.

## Rollout plan

1. **Done.** `/vexa-plan` and `/vexa-queue` — the two highest-value replacements, and the ones
   that remove the biggest reason to open the planner UI at all. Implemented in
   `src/vexa_poc/slack/planner_commands.py` (`PlannerCommands`), registered onto the same Bolt app
   `SlackMeetingBot` already owns (see `src/vexa_poc/slack/bot.py`) — the existing prompt/dispatch/
   outcome/stop-bot handlers are untouched.
   - `/vexa-plan` opens a modal (link, a combined date+time picker, optional title, optional
     silence minutes) and plans the meeting via the same `VexaClient.plan_meeting()` the form used
     — confirmation posts as an ephemeral message to whoever submitted it.
   - `/vexa-queue [filter]` posts the current queue in-channel (same statuses/15→10-row cap logic
     as the old table, filtered by title/native id if a filter arg is given), each meeting with a
     "View log" button (opens the status-transition history in a modal, fetched on click) and a
     "Cancel" button for still-cancelable (`scheduled`/`idle`) entries, gated by Slack's built-in
     `confirm` dialog.
   - Access control: anyone in the channel can use both, matching today's planner UI (no auth
     layer there either) — confirmed as the intended behavior for this pass.
   - Both need to be added under "Slash Commands" in the Slack app config; no Request URL needed
     over Socket Mode, same as the existing buttons/app_mention.
2. **Done.** `/vexa-cleanup` — the confirm-gated replacement for the planner UI's "Clean up
   everything" button. Deliberately built ahead of the rest of step 3 (`/vexa-recordings`) and
   step 2 (transcript direct-upload) since it doesn't depend on the still-open downstream-delivery
   question (see "Blocked on" above) — cancelling planned meetings, wiping local files, and
   pruning watch state are unaffected by where recordings/transcripts eventually end up.
   - The actual cleanup logic (cancel scheduled meetings, mark terminal meetings/recordings
     cleared, wipe local recording/transcript files, prune dead watch state) was extracted out of
     `planner_ui.py` into `src/vexa_poc/core/cleanup.py`'s `run_cleanup()`, shared by both the
     planner UI's button and this command — the planner UI's behavior is unchanged, just delegated.
   - `/vexa-cleanup` posts an ephemeral message (only visible to whoever ran it) with a button
     carrying Slack's native `confirm` dialog, mirroring the planner UI's `onsubmit="return
     confirm(...)"`. Confirming replaces the message with a "Cleaning up..." state, then the same
     summary text the planner UI's button already produces.
3. Switch transcript delivery to direct upload (Option A) on the existing outcome message — small,
   low-risk, immediately removes one HTTP endpoint's reason to exist. Add `/vexa-recordings` with
   on-click upload (Option B). Both still blocked on the downstream-delivery decision above.
4. Once everything above is in daily use and trusted, retire `vexa-planner-ui` from the default
   `vexa-services` set — keep the code around as a debugging fallback (it's genuinely useful for
   fast local iteration), just not part of the production run path.

## Open questions to confirm before building

- **Who can plan/cancel/cleanup?** Today the planner UI has no access control at all (anyone who
  can reach `localhost:8787` can do anything, including the destructive cleanup). Moving this into
  Slack raises the question directly: should `/vexa-cleanup` (and maybe `/vexa-plan`/cancel) be
  restricted to specific users/roles, or is "anyone in the channel" acceptable, same as it is
  today?
- **One shared channel, or per-planner DMs?** Right now everything posts to
  `SLACK_MEETING_CHANNEL`. Does planning stay in that same channel, or should the planning
  modal/queue view be more private (e.g., a DM with the bot) while only the final outcome posts to
  the shared channel?
- **Recording upload size ceiling** — worth checking your workspace's actual file-size limit before
  committing to Option A/B for longer meetings.

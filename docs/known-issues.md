# Known Issues

Bugs and quirks found while building and testing this project, split into what's actually fixed
here versus what's still open on Vexa's own side. Kept separate from the README on purpose — the
README describes how this project behaves today, not its debugging history.

## Resolved in this project

Fixed already; listed for context on why some of the code looks the way it does.

- **Stop-bot dropped the watch immediately**, so the real recording/transcript outcome was never
  reported after a manual stop — the Slack "Stopped by @you" message was the final word instead of
  an interim one. Fixed: the watch stays registered after a manual stop, so the normal outcome
  poller replaces that same card in place once Vexa confirms the final result.
- **No safety net for a bot stuck in Vexa's `stopping` status** — observed when a host removes the
  bot directly from the meeting UI. Vexa can sit at `stopping` indefinitely without a second
  `DELETE /bots` call. Fixed: after `STUCK_ADMISSION_TIMEOUT_MINUTES` stuck in `stopping`, this
  project re-issues the stop once as a nudge, then reports and gives up if it's still stuck a tick
  later.
- **`VexaClient.stop_bot()` raised a hard error on a 404** — happens whenever the bot was already
  released (by Vexa itself or an earlier stop call) before the request landed. A 404 on a DELETE
  is the desired end state, not a failure. Fixed: 404 is swallowed; every other status still
  raises.
- **Retrigger was blocked for `completed` meetings** — `completed` only means Vexa's own bot
  session ended; it isn't proof the real meeting is over. Fixed: `completed` was removed from the
  retrigger-blocked status set (same as `failed` already was) — a retrigger against a genuinely
  finished meeting just gets caught by the stuck-admission safety net instead.
- **Cleanup button reported success but completed meetings/recordings never disappeared from the
  planner UI's tables** — Vexa has no endpoint to delete a terminal meeting or its recording, only
  still-scheduled ones. Fixed: the cleanup button now also remembers cleared meeting ids locally
  and the queue/recordings rendering filters them out, so the tables actually empty out.
- **Transcript-not-saved Slack message pasted the raw exception text** (URLs, backend detail).
  Fixed: a short, non-technical reason is shown instead; the full technical error still goes to
  the server logs.
- **`REPO_ROOT` path depth bug** after moving `settings.py` into `core/` during the package
  restructure — `parents[2]` needed to become `parents[3]`.

## Open — Vexa-side, not fixable from this project

This project only talks to Vexa over its REST API (`POST /bots`, `GET /meetings`,
`DELETE /bots`, ...). Everything below happens inside Vexa's own bot container or backend
services, outside anything this codebase can influence directly.

### STT timeouts on CPU with `large-v3-turbo`

**Symptom:** every transcription request during a meeting fails after 4 retries
(`stt timeout: This operation was aborted`), producing zero transcript segments for the entire
meeting (`segments_captured: 0` on every affected meeting record), and logging
`STT DEGRADED (timeout)` in the bot container.

**Root cause:** `large-v3-turbo` is explicitly documented (in `deploy/transcription/.env`'s own
comments) as the GPU-tier model recommendation (`>10x real-time` on GPU). On CPU, even with
`COMPUTE_TYPE=int8`, it can't keep up with a continuous stream of ~150-225KB audio chunks arriving
faster than it can transcribe them, causing a growing backlog that eventually times out.

**Workaround:** switch `MODEL_SIZE` to a smaller model (`small`/`base`) in
`deploy/transcription/.env`, then force-recreate the worker container (`docker compose up -d
--force-recreate <transcription-worker-service>` — a plain `restart` doesn't reliably reload env
changes).

### nginx request-body buffering adds latency in front of the transcription worker

**Symptom:** a single small (~200KB) transcription request took 10+ seconds even though the
worker's own CPU never spiked — nginx logged `a client request body is buffered to a temporary
file` for that request.

**Root cause:** the transcription unit's nginx config (`deploy/transcription/nginx.conf` or
equivalent) buffers the upload to disk before forwarding it to the upstream worker by default.
Disk I/O for that temp file was slow enough (likely Docker Desktop/macOS bind-mount overhead) to
dominate the request latency.

**Workaround:** add `proxy_request_buffering off;` inside the `location /` block that proxies to
`transcription_workers`, then restart that container. (Be careful with any adjacent
`client_max_body_size` edit — a bare number with no unit suffix is bytes, not megabytes; there was
already a generous `client_max_body_size 500M;` set above that block, so no override was actually
needed there.)

## Known behavior (not a bug) — eviction finalize is slower when transcription is on

**What it looks like:** after a bot is evicted (kicked from the meeting), Vexa detects the removal
almost instantly (`🚨 Teams removal detected... Initiating graceful shutdown...` in the bot
container's log), but the meeting's status can take a while longer to actually reach `completed`
in Vexa and get reported — the planner UI keeps showing "recording" during that window. This was
initially suspected to be an indefinite hang with a chunk-upload race as the cause.

**Ruled out via a clean controlled test** (Vexa's own deployment `TRANSCRIBE_ENABLED` × this
project's `TRANSCRIBE_ENABLED`, all 4 combinations): it is not a hang, and Vexa's own deployment
setting has **zero** effect either way — confirming the documented behavior (`VexaClient.
dispatch_bot()` always sends an explicit `transcribe_enabled`, which always wins over Vexa's
deployment default). The only thing that actually governs it is this project's own
`config/.env` `TRANSCRIBE_ENABLED`. With it off, eviction resolves in a few seconds either way.
With it on, finalization always completes on its own without manual intervention — it just takes
noticeably longer, roughly scaling with how long the bot was in the meeting. The working
explanation: finalizing the meeting waits for the transcription pipeline to finish draining
whatever's still queued, so a longer meeting (more backlog) means a longer wait before the
`completed` status and the Slack report land — not a stuck process, just a slower one.

**Practical takeaway:** don't manually stop a bot just because the planner UI hasn't updated yet
right after an eviction with transcription on — give it time roughly proportional to the meeting's
length before assuming something's actually stuck (see the stuck-in-stopping safety net above for
what happens if it's genuinely stuck rather than just slow).

## Known behavior (not a bug) — the recording/transcript can be downloadable before the bot is confirmed done

**What it looks like:** the planner UI's recordings table can already show a `completed` recording
with working Download links for a meeting whose queue entry above it still says "Finished —
recording ready (evicted)" is not yet reported (or, seen live: still showed as if the bot were
in the meeting), i.e. before Vexa's own meeting status and this project's Slack outcome report have
actually caught up. Downloading the transcript at that point returned only 2 segments; downloading
it again after the bot was fully confirmed evicted returned 7 — the full, final set.

**Root cause:** `GET /recordings` and `GET /transcripts/{platform}/{native_id}` are independent
endpoints from `GET /meetings` — a recording can flip to `status: completed` (audio upload done)
and the transcript endpoint can already have live/in-progress segments queued up, both before the
*meeting's own* status has finished transitioning to `completed` and before this project's outcome
poller has confirmed and reported it. Transcript segments in particular stream in continuously
while a meeting is active/finishing up (see `Transcript.from_api`'s own docstring: a segment can be
`completed=False`, i.e. still a live draft) — fetching mid-stream is a legitimate, partial snapshot,
not an error.

**Practical takeaway:** a recording/transcript being downloadable from the planner UI's table is
**not** the same signal as the Slack outcome card / queue status actually going final. This project
already only fetches+saves a transcript automatically once `outcome.success` is confirmed true (see
`MeetingWorkflow._fetch_transcript_node`) — this note is about the planner UI's *manual* Download
links and the raw `vexa-get-transcript` CLI, which hit these endpoints directly and will happily
return whatever's there right now, complete or not. Treat a manually-downloaded transcript as
possibly-partial until the corresponding Slack outcome card (or the queue entry's status) has
actually gone final.

## Vexa-native mechanisms worth knowing about (not bugs — just easy to accidentally reinvent)

- **`evicted`** — Vexa's own bot detects being removed from a meeting (Teams: watches for the
  "You've been removed from this meeting" UI text) independently of any silence timeout, and
  reports it as a distinct reason.
- **Silence-based auto-leave** — `BOT_ALONE_SILENCE_WINDOW_MS` on Vexa's deployment side (default
  10 minutes), overridable per-dispatch via `automatic_leave.max_time_left_alone`
  (`BOT_SILENCE_LEAVE_MINUTES` in this project). Completion reason `left_alone`.
- **Four-hour active-time hard cap** — enforced entirely inside Vexa's own bot orchestrator
  (`orchestrator.ts`, `maxActiveMs`, default 14,400,000ms), independent of any setting this
  project sends. No need to reimplement this here.

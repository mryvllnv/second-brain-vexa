# Use Cases

Documented behavior of the Slack meeting-reminder workflow (`src/meeting_workflow.py`,
`src/slack_app.py`, `scripts/planner_ui.py`), as verified through live testing against a
self-hosted Vexa stack. All meeting identification in Slack and the planner UI uses the
platform's **native meeting id** (the Teams meeting id) — never Vexa's internal record id. In
Slack, the native id is always shown wrapped in backticks (e.g. `` `367204655901558` ``) — Slack's
own auto-linker has been observed reformatting long all-digit tokens in plain message text, and
backticks stop that from happening while keeping the id copy-pasteable.

Every button click (Yes/No, Stop bot, Retry) is attributed to whoever clicked it (`<@user_id>` in
the resulting text) and gives instant feedback — the message is edited to a transient state
("confirmed, sending Vexa now...", "Stopping...", "Retrying...") the moment the click lands,
before the underlying API call (which can take a few seconds) even starts, and the buttons involved
are dropped from that same edit so a second click can't fire a duplicate action. Where a message
already exists to fold a result into (the prompt someone clicked Yes on, a failure/decline message
someone clicked Retry on), the final result is edited into that same message rather than posted as
a separate reply underneath it — one message evolving through its lifecycle instead of a growing
chain of near-duplicate messages for the same event.

### Message formats

Each meeting gets exactly **one** Slack message for its entire lifecycle, split into two parts
that are updated independently:

- **Top-level text** — the durable facts (title, id, join link, who requested it). Set once, the
  moment a meeting is actually dispatched, and never edited again after that.
- **Attachment card** (Slack's colored-sidebar `attachments` mechanism) — the current *status*
  (awaiting a decision, sending, stopped, recording saved/failed, etc.) plus whatever
  button(s) apply right now. This is the only part that changes on every click or automated
  report; the top-level text is deliberately never touched again once set, so the message reads
  as one continuously-updated card, not a growing chain of near-duplicate messages.

Example of the same message across its lifecycle — the top line stays fixed, only the card below
it changes:

```
Top-level (frozen from dispatch onward):
📅 *Standup*
🆔 Meeting: `367204655901558`
🔗 <https://teams.microsoft.com/meet/abc|Join meeting>
👤 Requested by: <@U123>

Attachment card (evolves):
  [awaiting decision]  ❓ Send Vexa to record this meeting?                    (no color, Yes/No)
  [sending]            🚀 *Sending Vexa* — "Standup"                          (green, Stop bot)
                        📼 I'll report back here once the meeting ends...
  [outcome: success]   ✅ *Recording saved* — "Standup"                       (green, no button)
                        🕒 Started: 2026-08-11 15:00 UTC
                        🕔 Ended: 2026-08-11 15:32 UTC
                        ⏱️ Duration: 32m 15s
                        📼 Status: recording confirmed and saved successfully
```

Both the frozen top text and the initial prompt card include a clickable **Join meeting** link
(the same `meeting_url` used to dispatch the bot) — previously the only way to reach the actual
meeting from Slack was to already have the link elsewhere.

A meeting planned without a title no longer shows the generic "(untitled meeting)" everywhere —
`_meeting_title()` falls back to `"{Platform} meeting `{native_id}`"` (e.g. `` Teams meeting
`367204655901558` ``) whenever a native id is known, since Vexa's API doesn't expose any other
meeting metadata (organizer, calendar title) to fall back to. Only meetings with neither a title
nor a resolvable native id still show the fully generic string.

Dispatch confirmations, outcome reports, the stuck-admission message, a decline, and a manual stop
all carry a **colored sidebar** (Slack's `attachments` mechanism) on top of the emoji already in
the text — green (`good`) for success, red (`danger`) for a failure, amber (`warning`) for a
deliberate non-failure state (declined, manually stopped). Scanning back through a busy channel for
"which of these went wrong" is a color check, not a re-read of every message.

Started/Ended/Duration come from `vexa_client.check_outcome()`, which now also extracts
`started_at`/`ended_at` from the meeting's own `data.status_transition` log (`_extract_timing()`
in `vexa_client.py`) — `started_at` is the timestamp of the transition into `active` (the bot
actually got admitted and began recording, not just dispatched), `ended_at` is the transition into
whatever terminal status was reached. Vexa doesn't document a dedicated "recording duration" field,
and this repo never trusts the `meeting.completed` webhook's payload fields either way (see
`check_and_report_outcome_now`'s docstring) — everything shown is re-derived from the same
re-verified API state the outcome check already used.

Any of the three fields can legitimately be unavailable — most commonly `started_at` on a failure
where the bot never reached `active` at all (nothing ever started recording). Rather than a message
whose shape changes case to case, every field always appears, showing **"not available"** instead
of being silently dropped:

```
❌ *Recording failed* — "Standup2"
🕒 Started: not available
🕔 Ended: not available
⏱️ Duration: not available
⚠️ Reason: awaiting_admission_rejected
```

(id/join link/requester aren't repeated here — they're already in the frozen top-level text above
this card; see "Message formats" above.)

## 1. Happy path: plan → dispatch → record

1. A meeting is planned ahead of time via `plan_meeting.sh` or the planner UI (`POST /meetings`,
   `auto_join=false`). This gives the workflow a link/time to find and prompt about; Vexa's own
   auto-join sweep is never relied on (see `vexa_client.py` module docstring for why).
2. `meeting_workflow.py`'s poller finds the meeting inside `MEETING_PROMPT_LEAD_MINUTES` of its
   start time and posts a Slack prompt ("send Vexa to this meeting?") with Yes/No buttons,
   threaded per meeting.
3. Clicking **Yes** immediately edits the prompt to "confirmed by @you, sending Vexa now..." (and
   drops the Yes/No buttons), then dispatches the bot (`POST /bots`) and edits that **same
   message** in place with the real result once it's back — one message evolving through its whole
   lifecycle rather than a separate confirmation posted underneath it. A watch is registered
   (`vexa_watch_state.add_watch`) so the poller/webhook can report the outcome once the meeting
   ends. That message carries a **Stop bot** button (see use case 5) for as long as the bot is out
   there running.
4. The bot joins, records, and the meeting reaches a terminal status (`completed`). The poller (or
   the webhook fast-path, if configured) detects this, confirms a completed recording exists via
   `GET /recordings`, and posts the outcome in-thread.
5. The recording shows up in the planner UI's recordings table, grouped and downloadable by native
   meeting id.

Clicking **No** instead marks the meeting declined (`vexa_watch_state.mark_declined`) — the queue
badge reflects this rather than sitting on a permanent "awaiting response" state. That decline
message also carries a **Retry** button (use case 6) when a native id is known — declining is
often a "not yet"/misclick rather than a real "never," so recovering from it doesn't require the
typed `@mention` command either.

## 2. Retriggering a meeting that's already waiting, live, or finished — blocked

`dispatch_meeting_by_native_id()` resolves the native id to a Vexa meeting record and checks its
current status against `_ALREADY_HANDLED_STATUSES` before allowing a new dispatch:

| status | rejection message |
|---|---|
| `requested` | the bot is already on its way |
| `joining` | the bot is already joining |
| `awaiting_admission` | the bot is already waiting in the meeting lobby |
| `needs_help` | the bot is stuck and needs manual attention — check it before retriggering |
| `active` | the bot is already in the meeting, recording |
| `stopping` | the bot is already leaving the meeting |
| `completed` | this meeting already finished |

Any of these raises a `ValueError`, and `slack_app.py`'s mention handler posts that message
directly (no wrapping) instead of dispatching. This mirrors Vexa's own server-side guard — the
same case reaches `POST /bots` as a 409 ("An active meeting already exists for this platform/native
id") if this client-side check is ever bypassed.

## 3. Retriggering a failed meeting — allowed

`failed` is deliberately **not** in `_ALREADY_HANDLED_STATUSES`. Per an explicit design decision:
retriggering should only be blocked if the meeting is still running or already finished
successfully — a failure (e.g. admission rejected, evicted) is exactly the case where retrying
makes sense. Retriggering a `failed` meeting either reclaims the existing terminal record (if
Vexa's `POST /bots` allows it) or spawns a brand-new meeting record for the same native id;
`dispatch_bot_node` detects the latter case (a returned id different from the one resolved before
dispatch) and switches the watch to the new id so outcome reporting tracks the right attempt.

## 4. Sending a bot to a meeting that no longer exists in Teams — safety net

If a Teams meeting has been deleted (no link, only the native id), retriggering it does not fail
fast — Vexa still enters `awaiting_admission` because from the bot's side there's no way to
distinguish "meeting hasn't started yet" from "meeting doesn't exist." Left alone, this bot would
wait in `awaiting_admission` indefinitely.

`report_and_stop_stuck_admissions_once()` guards against this: any watched meeting still sitting
in a pre-active status (`requested`, `joining`, `awaiting_admission`, `needs_help`) for longer than
`STUCK_ADMISSION_TIMEOUT_MINUTES` (default 3) is force-stopped (`DELETE /bots/{platform}/{native_id}`)
and reported to Slack, threaded:

> Bot never joined "{title}" (`{native_id}`) — admission was ignored or the meeting no longer
> exists. (gave up after {elapsed} min stuck at status={status})

This message carries a **Retry** button (see use case 6), and the original dispatch confirmation's
Stop-bot button is cleared at the same time (see use case 5) — the bot this poller just force-
stopped is no longer running, so a button offering to stop it again would be stale.

This is this repo's own safety net, not a Vexa-side timeout — Vexa's docs don't confirm an
internal admission timeout, though `completion_reason: awaiting_admission_timeout` has been
observed empirically on some failures, suggesting Vexa may eventually time out on its own in some
cases too. This workflow's 3-minute check guarantees a bounded wait either way and prevents a
zombie watch (and a bot sitting silently in a dead lobby) from lingering forever.

## 5. Stopping a running bot — from Slack or the planner UI

A bot that's dispatched but going wrong (joined the wrong meeting, stuck, or just no longer
needed) can be force-stopped two ways, both wrapping `DELETE /bots/{platform}/{native_id}`
(`vexa_client.stop_bot`):

- **Slack**: the dispatch confirmation message (use case 1, step 3) carries a **Stop bot** button
  for the entire time a bot is out there running. Clicking it immediately edits the message to
  "Stopping..." (dropping the button so a second click can't race the first), then re-checks the
  meeting's current status — if it's already `completed`/`failed`, the follow-up edit reports
  "nothing to stop" instead of calling `stop_bot` against a meeting with nothing left running. On
  an actual stop, the watch is removed (`vexa_watch_state.remove_watch`) so no outcome/stuck-
  admission report follows for a meeting that was stopped on purpose, and the final edit names who
  stopped it ("stopped by @you").
- **Planner UI**: any meeting in a live status (`requested`, `joining`, `awaiting_admission`,
  `needs_help`, `active`, `stopping`) shows a **Stop bot** button in the queue, posting to
  `/stop_bot` — same `DELETE /bots/{platform}/{native_id}` call.

The Stop-bot button is also cleared automatically once the bot finishes on its own (normal outcome
report or the stuck-admission safety net) — the dispatch confirmation message is edited to drop
the button once there's nothing left to stop, so it never lingers looking actionable on a meeting
that's already done.

## 6. Retrying a failed dispatch — via button, not typed command

Every message where retrying makes sense carries a **Retry** button instead of requiring
`@Bot send vexa <native id>` typed by hand: a dispatch that failed outright, an outcome report
where the meeting itself failed, the stuck-admission timeout message, and a declined ("No")
prompt (use case 1). Clicking it runs the exact same `dispatch_meeting_by_native_id()` path as the
typed command, so the same `_ALREADY_HANDLED_STATUSES` guard (use case 2) applies — a stale click
on a meeting that's since gone live or finished on a separate attempt is rejected with a clear
reason, not silently retried.

Clicking it immediately edits the message to "Retrying by @you..." (rather than leaving the stale
original wording up, which would read as if nothing happened) — the button is gone the instant
it's clicked, before the retry dispatch even starts, so it can't be double-clicked into firing two
dispatches. That same message is then edited again, in place, with the real result once the
retry's dispatch call returns — the whole retry lifecycle plays out as edits to one message rather
than a growing chain of replies.

## Related safety nets (not separate use cases, but worth noting)

- **Stale scheduled-meeting cleanup**: a planned meeting that's never dispatched and sits more
  than `STALE_MEETING_CLEANUP_HOURS` (default 24) past its scheduled time is cancelled
  (`DELETE /meetings/{id}`) automatically, keeping the queue from accumulating abandoned plans.
- **Manual delete**: the planner UI exposes a "delete meeting" action for any meeting still in
  `scheduled`/`idle` status, for cleaning up declined or zombie plans without waiting on the
  24-hour auto-cleanup.
- **Concurrent-write safety**: `vexa_watch_state.json` (the shared watch-list file read/written by
  the poller, the Slack app, and the optional webhook receiver) is protected by an exclusive file
  lock (`fcntl.flock`) around every read-modify-write cycle, so simultaneous writes from different
  processes can't silently clobber each other.
- **Planner UI filter + freshness indicator**: a filter box above the queue/recordings tables
  hides rows client-side that don't match a title or native id substring (re-applied after every
  10s auto-refresh, so it stays in effect as the panels update). Each panel also shows an "updated
  Xs ago" label; if a fragment fetch fails, the label switches to "update failed, retrying..."
  instead of silently leaving stale content on screen with no indication anything's wrong.

## Current implementation

This repo, as it stands, covers the pipeline up through **recording only**:

```
Teams meeting → Vexa bot joins/records (audio only, no built-in STT) → recording downloaded
and confirmed via GET /recordings → Slack notified in-thread
```

Everything below this line — Onyx, metadata enrichment/transcription, diarization, action-item
extraction, the approval gate, and ClickUp — is **not implemented**. The six use cases and the
safety nets documented above are the entire current scope (see `docs/architecture.md`).

## Future implementation (planned, not built)

The intended pipeline once this is picked back up:

```
Recording (local, from current scope)
      |
      v
Push to Onyx: audio + metadata
      |
      v
Metadata enrichment pipeline: transcription + diarization
      |
      v
Enriched results (transcript + speaker labels) sent back to Onyx for indexing
      |
      v
Ask Onyx for action items / summaries (derived from the indexed transcript)
      |
      v
Action items go through an approval gate (human review)
      |
      v
Approved action items written to ClickUp as tasks
```

Notes on what's still undecided (see `docs/architecture.md`'s "Open questions" for the full list,
still open as of this doc):

- Onyx's actual ingest API shape (path, auth, multipart fields) is unconfirmed — nothing is
  built against it yet.
- How the metadata enrichment pipeline (transcription + diarization) is triggered from Onyx —
  webhook, polling, or a direct call — is not decided. This is a separate external microservice,
  not built or called from this repo.
- How action items/summaries get extracted from the enriched transcript — Onyx-native
  functionality, or a separate LLM extraction step before/after indexing — is undecided.
- The approval gate's shape (Slack approval, a review UI, email) and who approves is undecided.
- ClickUp write-back specifics (which list/space, field mapping from action items, dedupe logic
  on reruns) are undecided.

None of this changes the current scope's guarantees — the current pipeline stops cleanly at "
recording downloaded and confirmed," and every future stage above is purely additive once built.

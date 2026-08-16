# Vexa Test Cases

Your original list, kept as-is, plus additions filled in where you'd left gaps and a few new
categories that came up while debugging this session (marked *new*).

## 1. Happy paths

1. Schedule/send → admit bot → record/transcribe → remove bot → end meeting → bot stopped (evicted)
2. Schedule/send → admit bot → record/transcribe → stop bot (UI/Slack) → end meeting → bot stopped
   (stopped)
3. Schedule/send → admit bot → record/transcribe → 10 min silence threshold → bot stopped
   (`left_alone`)
4. Schedule/send → admit bot → record/transcribe → 4-hour hard cap → bot stopped
   (`max_bot_time_exceeded`)
5. Retrigger bot to a meeting that's currently running in Teams (not a Vexa retrigger — the actual
   Teams meeting is already in progress when the bot joins) → same path as above
6. Retrigger a failed meeting ("No" on the Slack prompt / incorrect meeting ID / dispatch failure)
   → same path as above
7. *(new)* Plan a meeting ahead of time (not an immediate send) → Slack lead-time prompt fires
   (`MEETING_PROMPT_LEAD_MINUTES` before start) → click Yes → same path as 1.1
8. *(new)* Manual/CLI dispatch (`vexa-send-bot`, no Slack/planning involved) → record/transcribe →
   `vexa-stop-bot` → recording and transcript both downloadable via CLI (`vexa-get-recording`,
   `vexa-get-transcript`)

## 2. Edge cases

1. Retrigger a meeting that's finished/non-existent → dispatch "succeeds" but the bot never gets
   admitted → stuck in `awaiting_admission` → force-stopped and reported after
   `STUCK_ADMISSION_TIMEOUT_MINUTES`, with a Retry button
2. *(new)* Retrigger a meeting that's currently live (`requested`/`joining`/`awaiting_admission`/
   `needs_help`/`active`/`stopping`) → blocked immediately with a clear "already ..." message, no
   second bot dispatched
3. *(new)* Click "No" on the Slack prompt → declined badge shown in the planner UI → click Retry
   on that same message later → dispatches successfully
4. *(new)* Click Stop bot on a meeting that already finished naturally (stale button click) →
   "nothing to stop" message, no `DELETE /bots` call actually made
5. *(new)* Click Stop bot twice in quick succession (double-click, or two people racing on the
   same message) → only one actually issues the stop; the button is dropped from the card after
   the first click lands
6. *(new)* Click Stop bot (Slack or planner UI) when Vexa has already released the bot on its own
   (a prior stop, or Vexa's own auto-leave, already completed) → no error surfaced, treated as
   already-stopped (idempotent)
7. *(new)* Bot stuck in `stopping` and never confirmed by Vexa on its own (host removes the bot
   directly from the Teams meeting UI instead of using the Stop bot button) → the stuck-stopping
   safety net re-issues the stop once as a nudge, then reports and gives up if still stuck a tick
   later
8. *(new)* Bot dispatched against a native id for a meeting that no longer exists in Teams at all
   (deleted meeting) → same failure path as 2.1 (Vexa can't distinguish "not started yet" from
   "doesn't exist")
9. *(new)* Cleanup button clicked while a meeting is actively running → the live meeting is left
   completely untouched; only still-scheduled and already-finished meetings are affected
10. *(new)* Cleanup button clicked with an empty queue and no recordings → summary reports zero
    counts across the board, no errors
11. *(new)* Delete a still-planned (`idle`/`scheduled`) meeting before its start time → succeeds;
    confirm the delete button disappears once a bot has actually been dispatched against it
    (record now owned by the bot lifecycle, Vexa 409s)
12. *(new)* Plan/dispatch a meeting with no title set → falls back to `"{Platform} meeting
    `{native_id}`"` consistently in both Slack messages and the planner UI
13. *(new)* Meeting URL includes a passcode → passcode is carried through correctly on dispatch,
    bot actually gets into the password-protected meeting (not just admitted to a lobby that never
    resolves)
14. *(new)* Dispatch while already at `max_concurrent_bots` → fails loud with a clear error in
    Slack (not a silent hang or a bot that never appears)
15. *(new)* Transcription requested but no STT backend configured on Vexa's deployment side →
    `POST /bots` 503s → dispatch failure reported clearly in Slack with a Retry button, not a
    generic/opaque error
16. *(new)* Transcription enabled and backend reachable, but produces zero segments for the whole
    meeting (STT ran, transcribed nothing) → recording is still reported as saved successfully;
    transcript line shows "not saved" with a friendly reason — a bad transcript never degrades the
    recording-success report
17. *(new)* Meeting reaches `completed` in Vexa, but the recording itself never finishes
    uploading → outcome is correctly reported as a **failure** ("no completed recording found"),
    not silently treated as success
18. *(new)* Two different Slack users interact with the same meeting's card (one clicks Yes,
    someone else later clicks Stop) → both attributions (`<@user_id>`) show correctly on their
    respective actions, no duplicate dispatch or duplicate stop
19. *(new)* `native_meeting_id` gets partially reformatted by Slack's own auto-linker before an
    `@Bot send vexa <id>` mention reaches the handler → the substring-match fallback in
    `find_meeting_by_native_id` still resolves it correctly
20. *(new)* A planned meeting sits long enough past its scheduled start to exceed
    `STALE_MEETING_CLEANUP_HOURS` without ever being dispatched → auto-cancelled by the poller
    sweep, disappears from the queue on its own

## 3. Infra / resilience cases *(new category)*

These are about the system surviving external failure, not the meeting lifecycle itself — worth
tracking separately since they're easy to skip in normal feature testing.

1. This project's own services (`vexa-services`) restart mid-meeting → the in-flight watch
   survives (state lives on disk in `vexa_watch_state.json`), and the poller picks the meeting back
   up and still reports its eventual outcome correctly after restart
2. Vexa's own stack becomes briefly unreachable (network blip, restart) while the poller is
   ticking → the tick logs the failure and retries next interval; doesn't crash the loop or drop
   the watch
3. Local disk full, or the `recordings`/`transcripts` directory not writable → a download fails
   with a clear error (Slack message and/or planner UI download response), doesn't crash the
   poller or block other meetings' downloads
4. The webhook fast-path (`vexa-webhook-server`) and the regular poller are both running when a
   meeting completes → the outcome is reported exactly once (no duplicate Slack message/edit),
   whichever path wins the race
5. `config/.env`'s `TRANSCRIBE_ENABLED` differs from Vexa's own deployment `.env` setting →
   confirm which one actually governs bot behavior for a given test (see `docs/known-issues.md`'s
   open item on this — worth a dedicated regression test once/if that gets root-caused upstream)

## 4. Slack planner commands — `/vexa-plan`, `/vexa-queue` *(new category)*

Covers `src/vexa_poc/slack/planner_commands.py` (rollout step 1 of
`docs/slack-planner-integration-plan.md`), replacing the planner UI's plan form and queue table.
The planner UI itself is untouched and still works — these are the same underlying calls
(`VexaClient.plan_meeting()`, `list_meetings()`, `delete_meeting()`) reached from Slack instead.

### 4.1 `/vexa-plan` happy paths

1. `/vexa-plan` → modal opens → fill link, date/time, title, silence minutes → Submit → ephemeral
   "Planned ..." confirmation, visible only to the submitter → meeting shows up in `/vexa-queue`
   and the planner UI's queue table identically
2. `/vexa-plan` → fill only the required fields (link + date/time, leave title and silence blank)
   → submits successfully, falls back to the same defaults `plan_meeting()` always used
   (untitled-meeting display fallback, no `automatic_leave` override)
3. Meeting planned via `/vexa-plan` reaches its lead time → the normal Slack prompt (Yes/No card)
   fires exactly the same as a meeting planned through the planner UI — no different code path
   after `plan_meeting()` returns

### 4.2 `/vexa-plan` edge cases

1. Submit with no meeting link → in-modal field error on that block, submission blocked, no
   `POST /meetings` call made
2. Submit with no date/time selected → in-modal field error on the date/time block
3. Submit with a non-numeric value in the silence-minutes field → in-modal field error on that
   block, other valid fields aren't lost (Slack modals preserve entered values on a validation
   error)
4. Submit all fields valid, but `plan_meeting()` fails (Vexa unreachable, 4xx/5xx) → modal closes
   (ack already sent), failure reported via the same ephemeral message channel as a success would
   use — confirm it doesn't fail silently just because the error surfaces after `ack()`
5. Two people submit `/vexa-plan` for the exact same meeting link/time closely together → both
   succeed independently (Vexa has no idempotency check here); confirm this is expected/acceptable
   rather than something this project should dedupe
6. Submit from a DM with the bot (no channel context) vs. from the shared meeting channel → both
   should behave the same; confirm the confirmation still reaches the right person either way

### 4.3 `/vexa-queue` happy paths

1. `/vexa-queue` with no filter → posts in-channel, visible to everyone, listing meetings in the
   same status set / same 10-row-cap-on-recency ordering as the planner UI's queue table
2. `/vexa-queue standup` → only rows whose title or native id contains "standup" (case-insensitive)
   are shown; a no-match filter shows the "no meetings match" message instead of an empty list
3. Click "View log" on a meeting row → modal opens with that meeting's status-transition history,
   formatted the same way as the planner UI's expandable log — fetched fresh at click time, not
   stale data from when `/vexa-queue` was originally posted
4. Click "Cancel" on a `scheduled`/`idle` row → Slack's confirm dialog appears first → confirm →
   meeting is cancelled in Vexa and the same message updates in place to no longer show that row
   (not a new message, and not a stale row with a dead button)
5. Click "Cancel" and then "Nevermind" on the confirm dialog → no `DELETE /meetings` call made,
   message unchanged

### 4.4 `/vexa-queue` edge cases

1. No meetings match `QUEUE_STATUSES_TO_SHOW` at all (fresh install / everything already cleared)
   → "no meetings yet" message, not an empty blocks array or an error
2. More than 10 meetings currently in-scope → only the 10 most recently updated are shown; confirm
   this matches what a person would expect vs. the planner UI's own 15-row cap (deliberately
   different — worth deciding if these should match)
3. A meeting in the queue has no `native_meeting_id` yet (very early in dispatch) → row still
   renders without erroring, just omits the `id:` bit rather than showing "None"
4. Click "Cancel" on a row that became un-cancelable between `/vexa-queue` being posted and the
   click (a bot got dispatched against it in the meantime, or Vexa 409s) → failure reported via an
   ephemeral message to the clicker, the shared message is left as-is rather than corrupted by a
   failed re-render
5. Click "View log" on a meeting that no longer resolves (`GET /meetings/{id}` fails) → modal still
   opens, showing the error text instead of a blank/broken modal
6. `/vexa-queue` posted, then the same meeting gets cleared via the planner UI's "Clean up
   everything" button before anyone clicks its buttons → clicking "View log"/"Cancel" on that now
   stale row still resolves against Vexa directly (doesn't depend on the message staying in sync
   with `cleared_meeting_ids`) — confirm the UX here is acceptable or whether stale rows should be
   handled some other way
7. Very long activity log (many status transitions on a meeting that flapped or was retried
   several times) → the modal's log text is truncated to the most recent activity rather than
   erroring on Slack's 3000-character text-object limit

### 4.5 Access-control note

Both commands are open to anyone in the channel by design (matches the planner UI, which has no
auth layer either) — not a gap to test around, just worth confirming stays true as this expands to
`/vexa-recordings`/`/vexa-cleanup` in later rollout steps, where "anyone can delete/cleanup" may
need revisiting (see the plan doc's open questions).

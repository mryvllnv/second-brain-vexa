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

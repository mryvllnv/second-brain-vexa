# Planned Architecture

```
Teams meeting
      |
      v
Vexa meeting bot  (joins call, records audio only — Vexa's built-in transcription is
      |            disabled: transcribe_enabled=false, recording_enabled=true)
      v
Recording downloaded and saved locally (get_recording.sh -> ./recordings/)   <- CURRENT SCOPE ENDS HERE
      |
      v  (future, not built)
Push to Onyx: audio + notes + action items  (no Onyx ingest endpoint confirmed yet)
      |
      v
Onyx forwards the audio to our own external transcription microservice
(separate service — out of scope for this repo)
      |
      v
Onyx indexing (transcript, notes, action items, decisions -> searchable index)
      |
      v
Action items extracted / confirmed
      |
      v
Approval gate     (human review before write-back)
      |
      v
ClickUp           (approved action items created as tasks)
```

## Decisions made so far

- Use only Vexa's **meeting bot** (join + record). Do NOT use Vexa's built-in agent/workspace
  chat feature — that responsibility moves to Onyx instead (later).
- **Do NOT use Vexa's built-in STT.** It's a paid add-on ($0.20/hr on top of bot infra, or
  bundled into paid plans) and we plan to use our own transcription microservice instead. Bots
  are dispatched with `transcribe_enabled=false, recording_enabled=true` — audio only.
- **Current scope of this repo: bot joins a Teams meeting, records audio, we download that
  recording and save it locally.** Nothing is pushed anywhere yet — the Onyx push described below
  is deliberately deferred and not implemented.
- Transcription will happen downstream of Onyx, via our own external microservice — not built or
  called directly from this repo.

## Open questions for next stages

- When to resume the Onyx push step, and what Onyx's actual ingest API shape looks like (path,
  auth, multipart field names) — nothing is built against it yet.
- How the external transcription microservice is triggered from Onyx (webhook, polling, direct
  call) — this repo will hand off audio to Onyx and stop there, once that step is turned back on.
- How action items/decisions get extracted from the eventual transcript — Onyx-native, or a
  separate LLM extraction step before indexing.
- What the approval gate looks like (Slack approval, a review UI, email) and who approves.
- ClickUp write-back: which list/space, task fields mapped from action items, dedupe logic for
  reruns.

## Not in scope for this POC

- Pushing recordings to Onyx (deferred — not implemented)
- The external transcription microservice itself
- Action item extraction
- Approval gate
- ClickUp integration
- Calendar auto-join
- Vexa agent / workspace chat
- Vexa's built-in STT (explicitly disabled, not just unused)

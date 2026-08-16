# Vexa Slack Bot — Demo Agenda (30 min)

| # | Section | Time |
|---|---|---|
| 1 | Project overview | 3 min |
| 2 | Feature overview (the Slack bot) | 5 min |
| 3 | What's in scope | 3 min |
| 4 | What's not covered | 2 min |
| 5 | Known bugs / limitations | 3 min |
| 6 | Live demo | 10 min |
| 7 | Next steps | 3 min |
| — | Buffer / Q&A | 1 min |

---

## 1. Project overview (3 min)

- Self-hosted Vexa meeting bot for Microsoft Teams — no vendor STT key, everything (audio,
  transcript) stays on our own infrastructure.
- Goal: capture meeting recordings and transcripts automatically, triggered from Slack, with zero
  manual file-wrangling.
- Step 1 of a larger pipeline — this prototype stops at "recording + transcript saved locally,"
  nothing pushed downstream yet.

## 2. Feature overview — the Slack bot (5 min)

- **Plan ahead**: register a meeting (link + time) via a local planner UI or CLI.
- **Slack asks first**: ~5 min before start, posts a card — Yes sends the bot, No declines.
- **One evolving message per meeting**: dispatch confirmation → Stop-bot button while it's running
  → final outcome (recording + transcript status), all edited in place — no growing thread of
  near-duplicate messages.
- **Manual control**: `@Bot send vexa <id>` to (re)trigger by hand, Stop bot / Retry buttons on
  every relevant message.
- **Local planner UI**: live queue + recordings table, download buttons, one-click cleanup for
  testing.

## 3. What's in scope (3 min)

- Slack-driven manual dispatch (deliberately not Vexa's own calendar auto-join — see bugs).
- Recording capture, confirmed and downloaded locally.
- Transcript capture, confirmed and downloaded locally (when transcription is enabled).
- Safety nets: a bot that never gets admitted is auto-stopped and reported; a bot stuck leaving
  gets a nudge before we give up and report it; retriggering is allowed for anything not currently
  live.

## 4. What's not covered (2 min)

- Pushing recordings/transcripts to any downstream system.
- Action-item extraction, approval workflow, ClickUp write-back.
- Vexa's own built-in agent / workspace chat.
- Calendar auto-join (deliberately unused).

## 5. Known bugs / limitations (3 min)

- Transcription on local CPU hardware is slow/unreliable with the default model — currently
  running with transcription off by default while we tune this; capture-only (recording) is
  solid.
- When transcription is on, a bot that gets kicked from a meeting is detected right away, but the
  final "done" status can take a while to land (roughly scales with meeting length) — not stuck,
  just slow.
- A handful of Slack/UI edge cases found and fixed this week: a stop button that could leave a
  message stuck, a bot stuck in "leaving" forever, a cleanup button that didn't actually clear the
  view. Full list in `docs/known-issues.md`.

## 6. Live demo (10 min)

1. Plan a meeting in the planner UI.
2. Show the Slack prompt, click Yes.
3. Show the queue updating live in the planner UI.
4. End the meeting (or click Stop bot) and show the final Slack card — recording + transcript
   status.
5. Download the recording/transcript from the planner UI.

## 7. Next steps (3 min)

- Decide on transcription hardware/model tradeoff (GPU vs. a faster CPU model) before turning
  transcription back on by default.
- File the open Vexa-side items upstream (`docs/known-issues.md`).
- Scope the next phase: downstream push, action-item extraction, approval gate.

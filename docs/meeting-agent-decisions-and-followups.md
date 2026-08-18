# Meeting Agent — Accepted Decisions & Open Follow-ups

Distilled from `meeting-agent-platform-evaluation.md` (2026-08-16): accepted
decisions and open follow-ups only — no rejected alternatives, no
exploration history, no Meetily evaluation. See that doc for the full
reasoning and evidence behind each decision.

Teams is prioritized: `vexa-teams-transcript-poc` already has a working
Teams + Vexa + Slack prototype to build on. Webex is next, with an accepted
path but several unconfirmed prerequisites. Slack is deferred indefinitely.

## Cross-platform (applies to every platform)

**Accepted:**

- Vexa handles meeting join/audio-capture; Onyx stays scoped to RAG only; a
  dedicated orchestrator agent routes between sub-agents rather than either
  one coordinating the other.
- Diarization: **Scribe** (the org's own transcription microservice from
  the metadata enrichment pipeline) transcribes Vexa's recorded audio with
  speaker identification, used as one shared pipeline across all platforms
  rather than per-platform native transcript APIs (which are paid on both
  Teams and Webex, violating the no-paid-API requirement). Scribe currently
  produces only generic speaker labels, not name-accurate attribution.
  Chosen over the alternative of upgrading Vexa's own self-hosted Whisper
  transcription to a GPU box with a larger model: a GPU upgrade would likely
  fix the CPU-timeout ("STT degraded") reliability bug, but Scribe is still
  the better long-term choice because it's platform-agnostic — it processes
  recorded audio regardless of capture source, so it applies as-is to Webex
  (which doesn't go through Vexa's bot at all), whereas an upgraded
  Vexa-native pipeline would only ever help Teams/Meet/Zoom.
- Dispatch layer: every meeting needs a required `on_behalf_of` field (user
  id, or team id + roster) set at dispatch time and carried through to
  notes/action items, so team-dispatched output still resolves to
  individual assignees. Template: reuse `vexa-teams-transcript-poc`'s
  existing `requester_id` pattern (threaded through dispatch state, watch
  state, and Slack cards).

**Open follow-ups:**

- Validate Scribe's real-world diarization accuracy against actual meeting
  recordings — no benchmark exists yet.
- Prototype the UI-signal correlation enhancement: timestamp a platform's
  "active speaker" UI indicator during the live meeting and correlate it
  against Scribe's speaker-labeled segments, to map generic labels to real
  names without a paid API.
- Design the dispatch-layer `on_behalf_of` parameter and downstream
  attribution handling for the per-user vs. per-team delegation modes.
- **Evaluate Vexa's custom-STT-endpoint feature as a transcription-reliability
  fix, separate from diarization.** Vexa can point `TRANSCRIPTION_SERVICE_URL`
  at any OpenAI-compatible speech-to-text backend, swapping out its
  self-hosted Whisper for a different transcription source — a third option
  alongside "GPU-upgrade Vexa's Whisper" and "do nothing," specifically for
  the CPU-timeout ("STT degraded") bug, independent of the Scribe diarization
  decision above. Two things to confirm before treating this as viable:
  (1) whether Scribe can serve this contract — synchronous per-chunk
  transcription of small, continuously-arriving audio windows in near
  real-time, not its current post-meeting batch processing of a full
  recording — since that same live-streaming cadence is exactly what caused
  the original timeout bug; (2) if not Scribe, whether some other
  OpenAI-compatible backend (self-hosted or otherwise) is worth standing up
  here purely to fix transcription reliability, keeping the Scribe
  post-processing step for diarization unchanged either way.

## Priority: Microsoft Teams (existing prototype)

**Accepted:**

- Automatic meeting planning: Microsoft Graph calendar change-notification
  webhooks (`/users/{id}/events`, `changeType: created,updated`) auto-register
  new meetings with Vexa. `/vexa-plan` remains as the manual fallback.
  **Implemented** — `src/vexa_poc/web/graph_calendar_webhook.py`
  (`vexa-graph-webhook` entry point / `graph-webhook` launchd service):
  validation handshake, `clientState`-checked notification handling, one
  subscription per `GRAPH_WATCHED_CALENDARS` entry, and a renewal loop that
  extends subscriptions well before Graph's ~3-day cap. `changeType:
  "deleted"` (auto-cancelling on a calendar cancellation) is explicitly not
  handled yet — see the open follow-up below. Setup walkthrough:
  `docs/microsoft-graph-calendar-webhook-setup.md`.
- Alternative/complementary planning path: Vexa's own ICS calendar sync
  (`/user/calendar`, a secret ICS address from Outlook's "Publish a
  calendar" feature) with the **global auto-join switch turned off**. This
  needs no OAuth, no Entra app registration, and no admin — the sync only
  populates Vexa's Upcoming list; actual bot dispatch still goes through
  this project's own explicit `dispatch_bot()` call (which already sets
  `transcribe_enabled` correctly), the same as `/vexa-plan` does today. This
  should sidestep the STT-degraded bug entirely, since Vexa's own auto-join
  sweep — the thing that mis-resolves `transcribe_enabled` — never dispatches
  anything when the global switch is off. Needs a live test to confirm.
- Bot join / audio capture: Vexa's existing headless-browser join (already
  built and working).
- Slack surface for planning/tracking: `/vexa-plan`, `/vexa-queue`,
  `/vexa-cleanup` — built and live in `vexa-teams-transcript-poc`.

**Open follow-ups:**

- Entra ID app registration is **done** (admin consent granted,
  `GRAPH_TENANT_ID`/`GRAPH_CLIENT_ID`/`GRAPH_CLIENT_SECRET` filled in), and
  `vexa-graph-webhook` is built and running as a launchd service. **Blocked
  on: a public endpoint.** Both `cloudflared` and `ngrok` were tried as local
  dev tunnels and neither can connect from this org's network — `cloudflared`
  timed out over its default QUIC/UDP protocol, and forcing TCP (`--protocol
  http2`) got an active connection reset instead, which points at a
  deliberate firewall policy against tunnel-as-a-service tools, not a config
  problem; `ngrok`'s download site was also unreachable from this network to
  even test as a fallback. Full detail and next options (IT allow-list
  request, testing from an unfiltered network, or skipping tunnels for a
  small always-on public host) in
  `docs/microsoft-graph-calendar-webhook-setup.md`'s Step 6.
- Build `changeType: "deleted"` handling (a second subscription per Graph's
  combination rules) to auto-cancel a planned meeting when its calendar
  event is cancelled — not in v1, see
  `docs/microsoft-graph-calendar-webhook-setup.md`'s note on this.
- Test the ICS-sync-with-auto-join-disabled path end to end (connect a
  Teams/Outlook calendar's secret ICS address, confirm imported meetings
  land as `idle`/`scheduled` without Vexa auto-joining, confirm this
  project's own dispatch still fires correctly) to confirm it actually
  avoids the STT-degraded bug — and decide whether it replaces or
  complements the Graph webhook path (no admin dependency vs. Graph's
  real-time webhook push).
- Update `vexa-teams-transcript-poc/docs/architecture.md` to name Scribe
  explicitly as the transcription owner (it currently documents using
  Vexa's own built-in STT directly — needs reconciling with this decision).
- Decide whether transcript/recording delivery goes straight to Slack
  (direct upload on the outcome message) or to Onyx for indexing — blocks
  `/vexa-recordings` and transcript direct-upload in the Slack rollout plan.

## Next: Webex

**Accepted:**

- Bot join: official Webex Service App Guest Management (JWT guest join)
  plus the Webex Meetings/Browser SDK to capture real audio/video streams.
  This is the current, supported successor to the now-EOL Guest Issuer
  mechanism.
- Diarization: same shared Scribe pipeline as Teams — no Webex-specific
  diarization work needed beyond feeding Scribe the captured audio.
- Automatic meeting planning: Webex's native `meetings` resource webhook
  (`event: created`) auto-registers new meetings with Vexa. No renewal loop
  needed (unlike Teams' Graph subscriptions).
- Attend-on-behalf: feasible, and more directly expressible than on Teams —
  the JWT guest token's `name`/`sub` claims set the joining identity to
  reflect who's being represented.

**Open follow-ups:**

- Confirm the org's current Webex plan/tier is sufficient for Service App
  guest creation (requires a paid tier + Full Admin Control Hub approval) —
  needs whoever manages the Webex subscription, not something researchable
  further from here.
- Get a Full Admin to register and approve the Webex Service App
  (`guest-issuer:write`/`guest-issuer:read` scopes) in Control Hub.
- Test whether a JWT-authenticated guest join satisfies the org's
  "meetings require login" policy — not yet tested against a real meeting.
- Register the `meetings: created` webhook; confirm whether
  `meeting:schedules_read`/`meeting:admin_schedule_read` can live on the
  same Service App as the guest-issuer scopes or needs a separate app.
- Derive the guest JWT's `sub` claim deterministically from `on_behalf_of`
  (never reused across different identities) once the dispatch-layer design
  is built.

## Deferred: Slack

**Accepted:**

- Slack meeting (Huddle) support is deferred indefinitely — not a budget
  question. Slack has no official bot-join API for Huddles at all, unlike
  Webex's paid-tier gap. Revisit only if Slack ships a join API, or if a
  proprietary paid workaround (e.g. Recall.ai) is ever deemed acceptable —
  currently ruled out by the no-paid-API requirement.

No open follow-ups — nothing actionable until Slack's API changes.

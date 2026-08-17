# Meeting Agent — Requirements, Platform Evaluation, and Open Gaps

Working notes from the meeting-agent design discussion (2026-08-16). Captures
requirements, the Vexa/Meetily evaluation, the two open platform gaps
(Teams diarization quality, Webex support), the workarounds explored and
why each was accepted/rejected, the broader orchestrator architecture
decision this workstream sits inside, and five follow-up research passes
(2026-08-16): the first evaluated and rejected an alternative diarization
approach (Microsoft Graph transcripts) and reaffirmed pyannote.audio as
the accepted path; the second added the accepted designs for automatic
Teams meeting planning and official Webex bot integration (Service App
Guest Management); the third confirmed the "attend on behalf" delegation
requirement is feasible on Webex (and more directly expressible there than
on Teams/Meet/Zoom) and added the matching automatic-planning design for
Webex meetings; the fourth formalized the diarization framework choice —
one shared pipeline instead of per-platform native APIs — as an explicit
first decision, after confirming Webex's own native transcript feature is
also paid-gated (Business plan and up), the same rejection reason already
established for Teams; the fifth replaced pyannote.audio with Scribe, this
org's own transcription/diarization microservice from the metadata
enrichment pipeline, as the shared framework — which also directly
resolves the "who owns transcription" question flagged as an open
inconsistency below.

## Requirements / use cases

- Speaker identification (diarization)
- Live transcription with multilingual support
- Agent should:
  - Take notes
  - Make action items
  - Create reminders before a meeting, based on past meeting action items
  - Attend on a user's or a team's behalf — see "Attend on behalf" clarification below
  - Extract screen recordings
  - Produce a meeting summary that the dispatching user approves before it's sent to Onyx for indexing

### Attend on behalf — clarification

"Attend on a user's or a team's behalf" covers two dispatch modes:

1. **Per-user delegation** — multiple people can each send the bot to a meeting as "their agent." The bot join needs to carry that user's identity (who it's representing), not just "a bot showed up."
2. **Team-level delegation** — a single bot instance can be dispatched to represent an entire team in one meeting.

Implementation implication: this is a dispatch-layer requirement, not a
meeting-bot-platform capability. Whatever triggers the bot join needs an
explicit "acting on behalf of X" parameter (one user or a team), and
everything downstream (notes, action items, reminders) needs to preserve
that attribution — e.g. a team-dispatched bot's action items still need to
be assignable to the correct individual team member, not just "the team."
This doesn't change the platform evaluation below; it's a requirement on
the orchestrator/dispatch layer sitting in front of whichever bot platform
is used.

**Design suggestion (2026-08-16 follow-up):** `vexa-teams-transcript-poc`
(a separate, already-built workstream in this project) already implements
the same shape of problem — a `requester_id` field threaded through the
dispatch state, the shared watch-state record, and every Slack card, so a
meeting stays attributed to whoever triggered it end to end. The same
pattern extends directly here: a required `on_behalf_of` field (a user id,
or a team id + roster) set at dispatch time, persisted alongside the
meeting record, and carried through to whatever produces action items — so
a team-dispatched bot's action items still resolve to individual assignees
rather than "the team" as a blob. Worth using that existing pattern as the
template rather than designing this from scratch.

## Platform evaluation

### Vexa

- Open source, self-hostable, no subscription required.
- Joins Google Meet / Microsoft Teams / Zoom as a regular participant via
  headless browser automation (not each platform's official bot API) — no
  OAuth or admin setup needed for Meet; works as a guest.
- Has its own agent for notes, action items, reminders.
- **Gap 1 — poor diarization on Teams**: cannot distinguish *who* spoke,
  only gives generic speaker tags. Diarization quality is fine in principle
  elsewhere but this is a real gap on Teams specifically.
- **Gap 2 — no Webex or Slack meeting support natively.** Webex has an
  accepted path via Cisco's own Service App Guest Management + Meetings
  SDK (see below), pending licensing/admin confirmation; Slack remains
  out of reach (no official bot-join API exists at all).

### Meetily

- Community edition only; disqualified on the same grounds as any
  "community/free tier of a paid product" — the pattern we explicitly
  ruled out, since the free tier withholds real functionality by design.
- Does not support speaker identification or "chat with your meeting" (per
  our own hands-on testing).
- AI-powered summaries, but no custom summary templates.
- No calendar integration, no auto-detect meetings, no accuracy-enhancing
  models.
- Note: Meetily's own marketing/blog content (surfaced repeatedly in
  research) claims it *does* support diarization, Teams, Webex, and Slack
  Huddles. This directly contradicts our own tested findings and comes
  from a self-promotional source — treated as unreliable, not used to
  override hands-on results.

### Decision

Use Vexa's agent to handle meeting-related workflows (join, transcribe,
notes, action items, reminders). Keep Onyx separate, scoped to RAG only —
a different workstream in the Second Brain project. An orchestrator agent
routes queries to the appropriate sub-agent (Vexa, Onyx, etc.) rather than
either sub-agent acting as the coordinator for the other.

This resolves an earlier open question (see prior discussion in this
project's history) about whether Onyx should be the single coordinator for
everything, including structured metrics questions, or whether it should
sit in front of the existing LangGraph coordinator as a router. Both were
rejected in favor of a dedicated orchestrator over domain-specific
sub-agents:

- **Onyx as full coordinator** (absorbing routing/entity-resolution/tool
  selection): workable, but trades away deterministic guardrails —
  alias/typo resolution against a registry, a discrete "did you mean X?"
  confirmation flow, and exact-routing test coverage — for LLM judgment
  calls. If ever pursued, the fix is to keep that guardrail logic inside
  the tool implementations themselves (tool does the resolution/approval
  gating, the LLM just relays the result) rather than trusting prompt
  instructions to reproduce it.
- **Onyx as a thin router in front of the LangGraph coordinator**:
  rejected as redundant — two separate LLM passes doing overlapping
  classification work (Onyx deciding to call the coordinator, then the
  coordinator's own classifier doing the real work), with no benefit.

**Open inconsistency flagged (2026-08-16 follow-up), largely resolved by
the 2026-08-16 Scribe decision below:** this Decision says "use Vexa's
agent" for notes/action items/reminders, but the Gap 1 workaround below
(Scribe on Vexa's captured audio) has Vexa doing audio-capture only, with
a separate microservice providing the actual diarization/transcription.
This turns out to be the same "who owns transcription" question already
open in `vexa-teams-transcript-poc`'s own `docs/architecture.md` — Scribe
is this org's own in-house metadata enrichment pipeline's transcription
microservice, which is exactly the "in-house metadata enrichment pipeline
downstream of Onyx" option that document's "Decisions made so far" section
originally specified, before Vexa's own built-in STT got wired in instead
during that project's build-out. Naming Scribe explicitly here converges
the two documents' answers to the same question — still worth an explicit
cross-reference/update in `vexa-teams-transcript-poc`'s own architecture
doc so it isn't left contradicting this one.

## Gap workarounds explored

### Diarization approach: one shared framework vs. per-platform native APIs

**This is the first choice to make, and everything under Gap 1 and Gap 2
below follows from it.** Two options:

- **Option A — one shared framework/library for diarization, used
  identically regardless of platform.** Vexa (or the Webex Meetings SDK,
  for Webex) only captures raw audio; a single pipeline does the actual
  speaker-separation work on top, the same code path no matter which
  platform the meeting happened on.
- **Option B — each platform's own native diarization API**: Microsoft
  Graph's `callTranscript` for Teams, Webex Assistant's transcript API for
  Webex. Real, name-based speaker attribution instead of anonymous voice
  clusters, but a different integration and a different set of
  capabilities/limits per platform.

**Decision (2026-08-16): Option A — Scribe, this org's own transcription
microservice from the metadata enrichment pipeline, as the one shared
framework.** Scribe already transcribes Vexa's recorded meeting audio with
speaker identification — currently generic speaker labels (Speaker 1,
Speaker 2, etc.), not accurate name attribution, but a real, already-built
in-house service rather than a third-party library that would need to be
newly adopted and self-hosted. (This section originally specified
pyannote.audio for this role; superseded 2026-08-16 by Scribe, which does
the same job as an existing internal service instead of a new external
dependency.) Option B is not just worse, it's not actually available
within this project's stated constraints, symmetrically, on both
platforms:

- **Teams**: Microsoft Graph's transcript/recording APIs run on a paid,
  Azure-billed usage model (see Gap 1's "Considered and rejected" note
  below) — already rejected.
- **Webex**: checked directly (2026-08-16) — Webex's own native
  transcript-with-speaker-names is a Webex Assistant feature, and Webex
  Assistant is **not available below the Business plan** (the free plan
  doesn't include it, and Webex's own docs describe it as a Business-tier-
  and-up capability). It also requires the meeting host to explicitly turn
  on Webex Assistant or Closed Captions before/during the meeting for a
  transcript to be generated at all — a dependency on host action this
  project's own bot dispatch can't fully control. Same rejection reasons
  as Teams: paid tier gate, plus platform-specific integration work that
  Option A avoids entirely.

Since the native option is unavailable on both platforms for the same
underlying reason (paid tier), not just one of them, Option A isn't a
compromise picked because Teams' native option happened to be blocked —
it's the only option that satisfies the "multi-platform, no paid API"
requirement on either platform. One pipeline, one accuracy profile (right
now: generic speaker labels only, not yet validated or benchmarked against
real meeting audio — see Gap 1 below), one place to improve it later as
Scribe's own diarization accuracy improves, rather than a per-platform
patchwork. The per-platform pieces stay limited to *joining/capturing
audio* (Vexa's headless browser for Teams/Meet/Zoom, the Service App Guest
Management + Meetings SDK for Webex) — diarization itself is
platform-agnostic and already happens downstream of that, in Scribe.

### Gap 1: Teams diarization quality

**Workaround (updated 2026-08-16): Vexa (audio capture) + Scribe, this
org's own transcription microservice from the metadata enrichment
pipeline, on top.** Don't rely on Vexa's built-in diarization; feed the
raw recorded meeting audio to Scribe instead, which already transcribes
Vexa's recordings with speaker identification. Matches the original plan
of using Vexa purely for bot-join/audio-capture and a separate pipeline
for processing, and keeps one consistent pipeline across every platform
Vexa supports (Teams, Meet, Zoom) rather than a Teams-only special case —
and unlike the original pyannote.audio plan, this is an already-built,
already-running internal service, not a new third-party dependency to
stand up and operate.

**Current limitation, stated plainly:** Scribe's speaker identification is
generic labels only right now (Speaker 1, Speaker 2, etc.), not accurate
name-based attribution — same functional shape as the original
pyannote.audio plan had, just from an in-house service instead of an
external library. Real name attribution is a later improvement to Scribe
itself, not something this integration adds on top.

**Enhancement worth prototyping alongside Scribe:** correlate Vexa's own
headless-browser UI scraping with Scribe's speaker labels — most meeting
platforms visually highlight whoever's currently speaking (a border/glow
on their video tile, or a name label), so timestamping that signal live
during the meeting and matching it against Scribe's labeled segments
afterward (Scribe runs on the recorded audio, after the meeting ends) could
map "Speaker 2" to a real name, closing the gap between "distinguishes
speakers" and "identifies speakers by name" without any paid API or admin
consent. Free and platform-agnostic (the same technique would apply to
Meet/Zoom/Webex too), but more fragile — breaks if a platform's UI
changes, same category of risk already accepted for the Gap 2 guest-join
workaround explored and rejected below.

Accuracy caveat: no internal benchmark exists yet for Scribe's speaker
labeling against real meeting audio (unlike pyannote.audio, which has
published third-party benchmarks — Scribe doesn't, being an internal
service) — worth an explicit validation pass before treating Gap 1 as
closed, not just assumed adequate because a service already exists.

**Considered and rejected (2026-08-16): Microsoft Graph's official
meeting-transcript API** (`callTranscript` / `onlineMeeting/transcripts`),
which returns Teams' own transcript with real, name-based speaker
attribution instead of voice clusters. Rejected on two grounds: (1) it
runs on a paid, Azure-billed usage model — Microsoft's own licensing docs
confirm the transcript/recording APIs are metered, not free beyond a
limited evaluation mode, which conflicts with this project's no-paid-API
requirement; (2) it's Teams-only, which would mean a fundamentally
different diarization pipeline for Teams than for every other platform
Vexa supports — against the project's requirement that the meeting agent
be multi-platform without per-platform special cases. Documented here so
it isn't silently re-proposed later without this reasoning attached.

**Status: accepted as the path forward — Vexa + Scribe, with the
UI-signal correlation enhancement worth a prototype spike.**

## Teams meeting + Vexa integration — automatic planning

**Accepted (2026-08-16) as the main choice: Microsoft Graph change
notifications (webhooks) on calendar events, not "Teams outgoing
webhooks."** These are two unrelated things — Teams' own "outgoing
webhook" feature only fires when a bot is @mentioned in a channel chat, it
has nothing to do with calendar/meeting creation. The correct mechanism is
Microsoft Graph's change-notification webhooks on the calendar resource
(`/users/{userId}/events`): subscribe to `created` events on a user's
calendar, Graph pushes a notification to a public HTTPS endpoint whenever
a new event appears, the handler fetches the event, checks whether it's a
Teams meeting (`isOnlineMeeting: true`, `onlineMeetingProvider:
teamsForBusiness`), and calls `plan_meeting()` automatically — the same
call `/vexa-plan` already makes, just triggered by the calendar instead of
a person.

- **Not a paid API.** Calendar read (`Calendars.Read` delegated, or
  `Calendars.Read.All` for org-wide/application permission) is standard,
  free Microsoft Graph — a different category from the metered
  communications/transcript APIs rejected above. One-time Azure AD app
  registration + consent, not a per-meeting or per-call cost.
- **Subscriptions expire and need renewal** — calendar event subscriptions
  are valid for roughly 3 days max, so a small renewal job is required.
  `vexa-teams-transcript-poc`'s `MeetingWorkflow.run_forever()` poller
  pattern is a directly reusable shape for that renewal loop.
- **Notification payloads are minimal by design** (just "this resource
  changed," no event body) — the handler has to do a follow-up `GET` to
  Graph for the actual title/time/join link before planning it. Same
  "nudge, then go verify directly" pattern already used by
  `vexa-webhook-server` for Vexa's own `meeting.completed` webhook.
- **Whose calendar to watch is a real design choice.** Per-user opt-in
  (each person consents to their own calendar being watched) maps directly
  onto the "per-user delegation" requirement in "Attend on behalf" above —
  the subscription is inherently scoped to that one person's calendar,
  which is also the natural place to attach the `on_behalf_of` attribution
  automatically. Org-wide (`Calendars.Read.All`, watching everyone) is
  possible but broader than needed for v1.
- `/vexa-plan` stays as the manual fallback — ad-hoc "Meet Now" links,
  externally-shared meeting URLs, or any gap while a subscription is
  renewing still need a manual path.

## Webex meeting + Vexa integration — automatic planning

**Accepted (2026-08-16) as the main choice: Webex's native `meetings`
resource webhook (`event: created`), simpler than the Teams design
above.** Unlike Teams, where meetings have to be filtered out of generic
calendar-event notifications, Webex has a purpose-built webhook resource
for exactly this — `POST /webhooks` with `resource: meetings, event:
created` fires "a new meeting was created," directly. The handler fetches
the full meeting via a follow-up `GET /meetings/{id}` and calls the
Webex-side equivalent of `plan_meeting()` — same relationship to
`/vexa-plan` as the Teams design: automatic by default, `/vexa-plan` as
the manual fallback.

- **Requires the `meeting:schedules_read` scope** (or
  `meeting:admin_schedule_read` for org-wide, admin-registered coverage)
  on a Webex Integration/Bot — a different scope from the `guest-issuer:*`
  scopes the Service App needs for the actual bot-join flow above. Not yet
  confirmed whether one app registration can hold both scope families or
  whether this needs a second, separate registration — worth checking when
  actually implementing this.
- **Payload is minimal by design**, same as everywhere else in this
  design — the webhook just says a meeting with a given `id` was created;
  the handler does the follow-up `GET` for title/time/join link before
  planning it. Same "nudge, then go verify directly" pattern already used
  by `vexa-webhook-server`.
- **Eventual-consistency caveat, stated directly by Cisco**: their own
  sync SLA is "webhook and REST resource in sync within 10 minutes for
  99.5% of cases" — so the immediate follow-up `GET` can occasionally
  404 or return stale data right after the webhook fires. Same category of
  caveat already documented in `docs/known-issues.md` for Vexa's own
  recording/transcript timing on the Teams side — handle the same way
  (retry with backoff, don't treat a momentary miss as a real failure).
- **No renewal loop needed** — unlike Graph's ~3-day calendar subscription
  expiry, a Webex webhook runs indefinitely once created, as long as it
  keeps returning successful HTTP responses (Webex only disables it after
  100 failed delivery attempts within 5 minutes). Genuinely simpler than
  the Teams side on this one point.
- `/vexa-plan` stays as the manual fallback here too, same reasons as
  Teams.

### Gap 2: Webex (and Slack) support

**Accepted (2026-08-16) as the main choice: the official Webex Bot API —
Service App Guest Management + the Webex Meetings/Browser SDK.** Note the
mechanism changed recently: the old "Guest Issuer" application type
(referenced in earlier exploration below) reached end-of-life on
2025-12-31 and can no longer be created — existing ones keep working, but
Cisco's own docs direct everyone to the replacement, "Service Apps" with
guest-management scopes (`guest-issuer:write`, `guest-issuer:read`). The
flow:

1. Register a Service App at developer.webex.com with the guest-issuer
   scopes, and get it approved by a Full Admin in Control Hub — Service
   App guest creation is inherently admin-approved (a stricter, more
   deliberate gate than the old Guest Issuer flow, which any developer in
   the org could create unapproved).
2. The Service App mints short-lived JWT guest tokens for an "agent"
   identity — an authenticated-but-not-a-real-account guest, not an
   anonymous unauthenticated join.
3. A custom app built on the Webex Browser/Meetings SDK uses that JWT to
   join a meeting as the guest and capture real audio/video media via the
   SDK's `LocalMicrophoneStream`/`LocalCameraStream` — this is Cisco's own
   supported mechanism for exactly the "meeting bot" pattern Vexa already
   uses for Teams/Meet/Zoom, replacing Vexa's headless-browser scraping
   with an officially supported SDK call for Webex specifically.
4. Feed the captured audio into Scribe, the same shared transcription
   microservice already used for the other platforms (see Gap 1) — one
   shared processing pipeline, the join mechanism is the only
   per-platform-specific piece.

**Attend-on-behalf feasibility on Webex (2026-08-16 follow-up): yes, and
more directly expressible here than on Teams/Meet/Zoom.** The guest JWT
the Service App mints carries a `name` claim (the guest's display name,
visible to other meeting participants) and a `sub` claim (a unique
identity for that guest) — both set by this project's own backend when it
signs the token. That means at dispatch time, once the orchestrator
resolves the `on_behalf_of` field (see "Attend on behalf" above), it can
set the guest's `name` directly — e.g. "Vexa — on behalf of Jane Smith"
for per-user delegation, "Vexa — Engineering Team" for team-level — so
other participants actually see who the bot represents inside the meeting
itself, not just as internal metadata the way it stays for Vexa's
Teams/Meet/Zoom join (where the bot's display name is generally just
"Vexa"). Two details to build in from the start:

- **Use a distinct `sub` per represented identity, not one shared bot
  identity.** Cisco's docs note that reusing the same `sub` across
  different displayNames can leak that guest's space/call history between
  sessions — `sub` should be derived deterministically from
  `on_behalf_of` (one stable subject per person or team, never shared
  across different represented identities).
- **Token lifetime is ~6 hours, no refresh token** — plenty for a normal
  meeting, but a very long one needs a "mint a fresh token and rejoin"
  fallback, similar in spirit to Vexa's own 4-hour hard cap already
  documented for Teams/Meet/Zoom.

**Licensing — open item, not resolved here.** Cisco's docs say "only paid
Webex subscribers may create guests" via Service Apps — the same paid-tier
gate the original Guest Issuer had, just enforced on the new mechanism.
There's no indication in the public docs that a *specific* tier above
"not Free" is required (the original Guest Issuer language was "lowest
paid tier"), but this needs to be confirmed directly rather than assumed:

- **Check the org's current plan** in Control Hub (Cisco's admin console)
  or with whoever manages the Webex subscription — if it's already any
  paid tier (Starter and above), that should be sufficient per the public
  docs, but this hasn't been verified against the account itself.
  Whether the current plan is fully sufficient, or whether it's worth
  discussing a tier change with the team, is exactly the kind of call that
  needs the actual account details in front of whoever owns that budget
  — not something to guess at from documentation alone.
- Separately from licensing: a Full Admin still needs to approve the
  Service App in Control Hub — an internal approval step, not a payment
  one.
- **Open question, not yet tested:** whether a JWT-authenticated guest
  token (an identity issued by the org's *own* Service App) satisfies this
  org's "meetings require login" policy. This is meaningfully different
  from the fully anonymous, unauthenticated join that was already ruled
  out below (option 4) — a Service-App-issued guest is cryptographically
  authenticated by the org's own registered app, not a random unauthenticated
  visitor. Worth testing directly against a real login-required meeting
  before assuming either way.

**Earlier options explored, kept for context (pre-2026-08-16 research):**

1. **Attendee** (attendee-labs/attendee, genuinely open source,
   self-hosted via Docker) — supports Zoom/Google Meet/Teams only; Webex is
   roadmapped but not built, Slack isn't supported. Doesn't close the gap.
   **Re-checked 2026-08-16: still roadmap-only, unbuilt — no change.**
2. **Recall.ai** — does support Webex (and Slack Huddles), but is a paid
   commercial API. Disqualified by the no-subscription requirement — and
   superseded by the official Service App path above, which doesn't need a
   third-party commercial layer.
3. ~~Cisco's official Webex Bot API (Guest Issuer app)~~ — **superseded**:
   Guest Issuer reached end-of-life 2025-12-31; see the Service App
   Guest Management path above, which is the current version of this same
   idea.
4. **Guest-join browser automation** (replicating Vexa's own approach:
   headless browser joins the meeting as a fully anonymous, unauthenticated
   guest via the meeting URL, captures tab audio, feeds it to Scribe —
   bypassing any official Cisco API entirely).
   **Ruled out**: our Webex meetings require login, and this option is
   specifically the *unauthenticated* join case, distinct from the
   JWT-authenticated Service App guest above.
5. **Logged-in service-account automation** (a real, dedicated Webex login
   — potentially a free-tier account — driven by browser automation,
   joining as a normal invited participant rather than an anonymous
   guest). Not recommended: it requires someone to invite that service
   account into every meeting, is a bigger fragility/ToS risk than
   guest-join automation, and Webex can change their web client UI at any
   time with no vendor support to fall back on. Superseded in practice by
   the officially-supported Service App SDK path above, which doesn't
   depend on scraping a UI that can change.

**Status: Service App Guest Management + Webex Meetings SDK accepted as
the main choice for Webex, pending (a) confirming the org's current Webex
plan is a sufficient paid tier — or discussing an upgrade with the team,
(b) Full Admin approval of the Service App in Control Hub, and (c) testing
whether a JWT guest join satisfies the login-required meeting policy.**

**Slack — confirmed structurally closed, not just unaddressed (2026-08-16
follow-up):** Slack has no official API for a bot to join a Huddle at all
— this isn't a pricing-tier gap the way Webex's is, there is simply no
join-as-guest or bot-join endpoint for Huddles. Recall.ai's Slack Huddle
support is a proprietary workaround built on non-public mechanisms, not
something replicable for free by Attendee or anyone else. This closes
open-follow-up #1 below for Slack specifically: it isn't a matter of
budget or more research, there is currently no free/open-source path at
all, full stop.

## Open follow-ups

- ~~Confirm whether Webex (and Slack) meeting coverage is a hard v1
  requirement or can be deferred, given no viable free/open-source path
  currently exists.~~ **Superseded 2026-08-16:** Webex now has an accepted
  official path (Service App Guest Management + Webex Meetings SDK, see
  above) rather than being deferred — the remaining work is the licensing
  confirmation and admin approval items below, not a defer decision. Slack
  is still deferred: no official bot-join API exists at all, confirmed
  structurally closed, not a budget question.
- **New (2026-08-16):** confirm the org's current Webex plan is a
  sufficient paid tier for Service App guest creation — check Control Hub
  or with whoever manages the Webex subscription — and if not, take the
  tier discussion to the team.
- **New (2026-08-16):** get a Full Admin to register and approve the
  Webex Service App (guest-issuer scopes) in Control Hub.
- **New (2026-08-16):** test whether a JWT-authenticated Service App guest
  join actually satisfies this org's "meetings require login" policy,
  before building the full Webex bot pipeline on that assumption.
- **New (2026-08-16):** set up the Microsoft Graph calendar-subscription
  app registration (Azure AD app + `Calendars.Read`/`Calendars.Read.All`
  consent) and decide per-user opt-in vs. org-wide watching before building
  the auto-planning webhook handler and its renewal loop.
- **New (2026-08-16):** register the Webex `meetings: created` webhook and
  confirm whether the `meeting:schedules_read` scope it needs can live on
  the same Service App as the `guest-issuer:*` scopes, or requires a
  separate app registration.
- **New (2026-08-16):** derive the Webex guest JWT's `sub` claim
  deterministically from `on_behalf_of` (never reused across different
  represented identities) when building the dispatch-layer attribution
  design.
- **Updated (2026-08-16):** validate Scribe's real-world speaker-labeling
  accuracy against actual meeting recordings (no published benchmark
  exists for an internal service, unlike the pyannote.audio plan this
  superseded) before treating Gap 1 as fully closed, and prototype the
  UI-signal correlation enhancement to see how reliably it maps Scribe's
  generic labels to real names.
- Design the dispatch-layer "acting on behalf of" parameter and downstream
  attribution handling for the per-user vs. per-team delegation modes —
  see the design suggestion under "Attend on behalf" above (reuse
  `vexa-teams-transcript-poc`'s existing `requester_id` pattern as the
  template).
- **Updated (2026-08-16):** update `vexa-teams-transcript-poc`'s own
  `docs/architecture.md` to reflect that Scribe (named explicitly here) is
  the in-house metadata enrichment pipeline that document's original
  "Decisions made so far" already specified for transcription — that
  project currently uses Vexa's own built-in STT instead, which is what
  the "Open inconsistency flagged" note above is really about; the two
  documents should agree on one answer, not describe two different plans.

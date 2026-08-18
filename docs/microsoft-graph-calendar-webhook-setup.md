# Microsoft Graph Calendar Change-Notification Webhooks — Setup Guide

Step-by-step for standing up automatic Teams meeting planning via Microsoft Graph calendar
webhooks, starting from zero (no Entra app, no endpoint, nothing configured yet). This
implements the "Priority: Microsoft Teams" auto-planning decision in
`meeting-agent-decisions-and-followups.md`.

End state: whenever a new Teams meeting is created on a watched calendar, Graph pushes a
notification to a public HTTPS endpoint this project runs, which fetches the event's details and
calls `plan_meeting()` — the same call `/vexa-plan` already makes, just triggered by the calendar
instead of a person.

**Status: implemented.** The receiver, subscription bootstrap, and renewal loop described in Step
5 are built at `src/vexa_poc/web/graph_calendar_webhook.py` (`vexa-graph-webhook` entry point,
`graph-webhook` launchd service) — Step 5's code block is the real module now, not a sketch. What's
left is Steps 1–4 (the Entra ID app registration itself, which nobody can do on your behalf) and
Steps 6–8 (a public endpoint, the actual subscription creation via `ensure_subscriptions()` running
on startup, and a live end-to-end test).

## Prerequisites

- An account with **Global Administrator** or **Application Administrator** rights in the org's
  Microsoft Entra tenant (needed for app registration + admin consent — see the earlier answer on
  accessing Entra ID if you don't have this).
- A publicly reachable HTTPS endpoint (a tunnel like `ngrok`/`cloudflared` for testing; a real
  hosted URL before production — see Step 6).
- This project's existing `Settings`/`.env` pattern and `VexaClient.plan_meeting()` (already used
  by `/vexa-plan`) — this guide adds a new module alongside `webhook_server.py`, it doesn't touch
  the existing Vexa webhook receiver.

## Step 1 — Register the app in Entra ID

1. Go to [entra.microsoft.com](https://entra.microsoft.com) (or `portal.azure.com` → search
   "Microsoft Entra ID").
2. **App registrations** (left sidebar) → **New registration**.
3. Name it something identifiable, e.g. `vexa-teams-calendar-webhook`.
4. **Supported account types**: "Accounts in this organizational directory only" (single tenant —
   this project only needs to watch calendars inside your own org).
5. Leave **Redirect URI** blank — this app uses the client-credentials flow (no user sign-in), no
   redirect needed.
6. Click **Register**.
7. On the app's **Overview** page, copy and save:
   - **Application (client) ID**
   - **Directory (tenant) ID**

## Step 2 — Grant API permissions

1. On the app, go to **API permissions** → **Add a permission** → **Microsoft Graph** →
   **Application permissions** (not Delegated — application permissions don't need a signed-in
   user, which is what you want for a background service watching calendars).
2. Search for and add **`Calendars.Read`** (org-wide read on all users' calendars) —
   or `Calendars.ReadBasic.All` if you only need existence/time/subject, not full event details;
   Graph's own change-notification docs recommend `Calendars.Read` since you'll need the full
   event body on the follow-up `GET` anyway.
3. Click **Grant admin consent for `<your org>`** — this button only works if you (or whoever's
   doing this step) has admin rights; otherwise it's greyed out and needs to be done by an actual
   admin. Confirm the status column shows **Granted**.

<sub>Note: this grants org-wide read access to *every* calendar in the tenant. If you want to
start scoped to specific users instead of the whole org, application permissions don't support
that natively — you'd need delegated permissions + per-user OAuth consent instead, which is a
materially bigger build (auth code flow, refresh token storage, a consent screen per user). Start
with application permissions for the fastest path to a working v1; revisit per-user scoping later
if broad calendar access turns out to be a problem.</sub>

## Step 3 — Create a client secret

1. **Certificates & secrets** → **New client secret**.
2. Give it a description and an expiry (Microsoft caps this at 24 months max — put a reminder on
   your calendar to rotate it, or use a certificate instead of a secret for longer-lived
   auth if you want to avoid this).
3. **Copy the secret's *value* immediately** — it's shown once and never again. Store it the same
   way this project stores `VEXA_API_KEY`/`SLACK_BOT_TOKEN` (in `config/.env`, gitignored).

You now have three values: `GRAPH_TENANT_ID`, `GRAPH_CLIENT_ID`, `GRAPH_CLIENT_SECRET`.

## Step 4 — Get an access token (client-credentials flow)

Sanity-check the app registration works before writing any code:

```bash
curl -X POST "https://login.microsoftonline.com/$GRAPH_TENANT_ID/oauth2/v2.0/token" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  -d "client_id=$GRAPH_CLIENT_ID" \
  -d "client_secret=$GRAPH_CLIENT_SECRET" \
  -d "scope=https://graph.microsoft.com/.default" \
  -d "grant_type=client_credentials"
```

A successful response returns an `access_token` (a JWT, ~1 hour lifetime) and `expires_in`. If
this fails, fix it here before moving on — every later step depends on this working.

Test it against Graph directly:

```bash
curl -H "Authorization: Bearer $ACCESS_TOKEN" \
  "https://graph.microsoft.com/v1.0/users/<someone>@yourorg.com/events?\$top=1"
```

## Step 5 — Build the webhook receiver

This project already has a receiver pattern in `src/vexa_poc/web/webhook_server.py` (stdlib
`http.server`, `ThreadingHTTPServer`, settings-driven). Add a **new, separate** module —
`src/vexa_poc/web/graph_calendar_webhook.py` — rather than overloading the existing one; it's a
different protocol (Graph's validation handshake, `clientState` checking) with a different path.

Key behaviors it needs, per Graph's contract:

1. **Handle the validation handshake.** When you create the subscription (Step 7), Graph
   immediately `POST`s to your endpoint with a `validationToken` query param and
   `Content-Type: text/plain`. You must respond within 10 seconds with `200 OK`,
   `Content-Type: text/plain`, and a body containing the **URL-decoded** token, verbatim. Get this
   wrong (wrong content type, encoded token, non-200) and the subscription creation fails outright.
2. **Handle real notifications.** Every other `POST` to the path is a change-notification payload
   (a `{"value": [...]}` array of `changeNotification` objects). Respond `200` within 3 seconds
   *before* doing any real work — Graph throttles/drops notifications to slow endpoints (see the
   "Throttling" note below). Do the actual processing (fetch event, plan meeting) on a background
   thread, same pattern `webhook_server.py` already uses for Vexa's own webhook.
3. **Verify `clientState`.** Every notification carries the `clientState` string you set when
   creating the subscription — check it matches a secret value you generated, and reject (or at
   least don't act on) anything that doesn't match. This is Graph's equivalent of a signature check
   and is fully documented (unlike Vexa's own webhook signature, which `webhook_server.py`'s
   docstring notes is unconfirmed/reverse-engineered) — there's no excuse to skip it here.

Sketch (matching this project's existing style):

```python
"""
GraphCalendarWebhook -- receiver for Microsoft Graph calendar change notifications. Watches for
new Teams meetings and calls VexaClient.plan_meeting() automatically, the same call /vexa-plan
already makes. See docs/microsoft-graph-calendar-webhook-setup.md for the full setup.
"""

from __future__ import annotations

import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

from ..core.settings import Settings
from ..vexa.api_client import VexaClient


class _GraphWebhookHandler(BaseHTTPRequestHandler):
    @property
    def owner(self) -> "GraphCalendarWebhook":
        return self.server.owner  # type: ignore[attr-defined]

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != self.owner.settings.graph_webhook_path:
            self.send_response(404)
            self.end_headers()
            return

        # 1. Validation handshake -- Graph sends this once, synchronously, when the subscription
        # is created (and again for lifecycleNotificationUrl if you set one).
        query = urllib.parse.parse_qs(parsed.query)
        if "validationToken" in query:
            token = urllib.parse.unquote(query["validationToken"][0])
            body = token.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        # 2. Real notification -- ack fast, process on a background thread.
        length = int(self.headers.get("Content-Length", 0))
        raw_body = self.rfile.read(length) if length else b""
        self.send_response(202)
        self.end_headers()

        try:
            payload = json.loads(raw_body.decode() or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        for notification in payload.get("value", []):
            if notification.get("clientState") != self.owner.settings.graph_client_state:
                print(f"[graph_webhook] clientState mismatch, ignoring: {notification!r}")
                continue
            threading.Thread(
                target=self.owner.handle_notification, args=(notification,), daemon=True
            ).start()


class GraphCalendarWebhook:
    def __init__(self, settings: Settings, client: VexaClient):
        self.settings = settings
        self.client = client
        self._token: str | None = None

    def _get_token(self) -> str:
        resp = requests.post(
            f"https://login.microsoftonline.com/{self.settings.graph_tenant_id}/oauth2/v2.0/token",
            data={
                "client_id": self.settings.graph_client_id,
                "client_secret": self.settings.graph_client_secret,
                "scope": "https://graph.microsoft.com/.default",
                "grant_type": "client_credentials",
            },
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()["access_token"]

    def handle_notification(self, notification: dict) -> None:
        resource = notification.get("resource")  # e.g. "Users/{id}/Events/{event_id}"
        if not resource:
            return
        token = self._get_token()
        resp = requests.get(
            f"https://graph.microsoft.com/v1.0/{resource}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        if resp.status_code == 404:
            print(f"[graph_webhook] event {resource} not found yet (eventual consistency), skipping")
            return
        resp.raise_for_status()
        event = resp.json()

        if not event.get("isOnlineMeeting") or event.get("onlineMeetingProvider") != "teamsForBusiness":
            return  # not a Teams meeting -- ignore

        join_url = (event.get("onlineMeeting") or {}).get("joinUrl")
        if not join_url:
            return

        self.client.plan_meeting(
            title=event.get("subject") or "Untitled meeting",
            scheduled_at=event.get("start", {}).get("dateTime"),
            meeting_url=join_url,
        )
        print(f"[graph_webhook] auto-planned: {event.get('subject')!r} -> {join_url}")

    def serve_forever(self) -> None:
        server = ThreadingHTTPServer(("0.0.0.0", self.settings.graph_webhook_port), _GraphWebhookHandler)
        server.owner = self  # type: ignore[attr-defined]
        print(f"[graph_webhook] listening on 0.0.0.0:{self.settings.graph_webhook_port}{self.settings.graph_webhook_path}")
        server.serve_forever()
```

Adjust `plan_meeting()`'s actual signature/kwargs to match `VexaClient`'s real method — this is a
sketch of the shape, not a drop-in.

<sub>Note the `resp.status_code == 404` handling: notification payloads are minimal by design (just
"this resource changed"), so the follow-up `GET` can occasionally race the event actually being
readable — same "nudge, then go verify directly, tolerate a miss" pattern already used for Vexa's
own webhook and Webex's `meetings: created` webhook.</sub>

Add the new settings fields to `Settings` (`core/settings.py`) and `.env.example`, following the
existing pattern:

```python
graph_tenant_id: str | None = None
graph_client_id: str | None = None
graph_client_secret: str | None = None
graph_client_state: str | None = None  # random secret, generate once, e.g. `python -c "import secrets; print(secrets.token_urlsafe(32))"`
graph_webhook_port: int = 8789
graph_webhook_path: str = "/webhooks/graph-calendar"
graph_webhook_public_url: str | None = None
```

## Step 6 — Expose the endpoint publicly

**For testing:** use `ngrok http 8789` or `cloudflared tunnel --url http://localhost:8789` — either
gives you a public HTTPS URL forwarding to your local process with the real response synchronously
passed through (unlike `smee.io`, which doesn't work here — see the earlier answer on why). Note
the URL; it'll be `https://<random>.ngrok-free.app` or similar.

<sub>**Known blocker on this org's network (2026-08-17): both tunnel tools failed to connect at
all.** `cloudflared` (default QUIC protocol) hung with `failed to dial to edge with quic: timeout:
no recent network activity` — outbound UDP to Cloudflare's edge (port 7844) is blocked. Forcing
`--protocol http2` (TCP instead of UDP, same port) didn't help either — the connection was actively
reset (`TLS handshake with edge error: ... read: connection reset by peer`), which is a firewall
*actively terminating* the connection rather than just dropping a blocked port, consistent with a
deliberate corporate policy against tunnel-as-a-service tools (also consistent with the SSL
inspection already observed on this network for unrelated HTTPS traffic — see the earlier `ngrok`
Homebrew-cask download failure). `ngrok`'s own download site was also unreachable from this network,
so it couldn't even be tested as a fallback. **Conclusion: local dev tunnels are not usable from
this network as currently configured** — this isn't a code or config problem, it's a network
policy blocking outbound tunnel traffic at the firewall. Options, in order of least to most
effort:
1. Ask IT to allow-list the relevant domains/ports for `*.trycloudflare.com` or ngrok's connect
   endpoints, framed as "temporary public endpoint needed for a Microsoft Graph webhook
   integration."
2. Test from a network without this filtering (a personal hotspot, home network) purely to prove
   the receiver code works end to end, before worrying about where it's hosted long-term.
3. Skip tunnels entirely and host `vexa-graph-webhook` on a small always-on box with a real public
   IP (a cheap VPS, a free-tier cloud VM) — arguably the right answer for production anyway (see
   "For production" below), so if tunnels are dead-on-arrival here, this may be worth doing sooner
   rather than later instead of continuing to fight the network.</sub>

**For production:** this needs a stable, always-on public HTTPS URL — a tunnel URL that changes on
every restart means re-creating the subscription each time. Deploy `graph_calendar_webhook.py`
somewhere with a fixed address (same host as `webhook_server.py` if it already has one, or a small
always-on box/container) before relying on this for real.

## Step 7 — Create the subscription

With your endpoint running and publicly reachable, create the subscription:

```bash
curl -X POST "https://graph.microsoft.com/v1.0/subscriptions" \
  -H "Authorization: Bearer $ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "changeType": "created,updated",
    "notificationUrl": "https://<your-public-url>/webhooks/graph-calendar",
    "resource": "/users/<someone>@yourorg.com/events",
    "expirationDateTime": "2026-08-20T00:00:00.0000000Z",
    "clientState": "<the same random secret you put in GRAPH_CLIENT_STATE>"
  }'
```

- `changeType: "created,updated"`, not just `"created"`. A bare event created first and given a
  Teams link afterward, or a rescheduled time, both arrive as `updated` notifications — watching
  `created` alone misses those real cases and never auto-plans them.
- `resource`: start with one specific user's calendar to test end to end. For org-wide watching
  later, Graph doesn't support a single subscription across "all users" — you'd subscribe per
  user (or look into Graph's newer resource-agnostic subscription patterns if watching many
  calendars becomes a scaling concern).
- `expirationDateTime`: calendar-event subscriptions cap at **~4230 minutes (~3 days)** from now —
  Graph rejects anything longer. Keep this near-max for now; Step 9 covers renewal.
- If this call succeeds, Graph will have already hit your endpoint's validation handshake
  (Step 5.1) *before* returning `201` — if your endpoint isn't live and correct yet, this call
  fails with a 400 naming the validation failure, not a mysterious hang.

A `201` response returns a `subscriptionId` — save it, you'll need it for renewal (Step 9) and
deletion.

**Follow-up, not in v1: handling cancellations (`deleted`).** Auto-removing a planned meeting when
its calendar event is cancelled would mean also watching `changeType: "deleted"` — but Graph's
docs note `deleted` notifications for calendar events carry less payload and, for some resources,
can't be combined with `created`/`updated` in the same subscription. That likely means a **second,
separate subscription** on the same `resource` just for deletes, feeding a handler that calls
Vexa's `DELETE /meetings/{id}` (or `{platform}/{native_meeting_id}`) on a still-planned record —
mirroring what ICS calendar sync already does natively. Confirm the exact combination rules against
Graph's docs for `/events` before building this; it's additive to the created/updated path above,
not blocking it.

## Step 8 — Confirm it end to end

1. Create a test Teams meeting on the watched calendar (Outlook → New meeting → Teams meeting →
   Send).
2. Watch your endpoint's logs — you should see a notification arrive within seconds, the follow-up
   `GET` to fetch the event, and `plan_meeting()` firing.
3. Confirm the meeting shows up in `/vexa-queue` as `idle`/`scheduled`, same as if you'd run
   `/vexa-plan` manually.

## Step 9 — Renewal loop

Subscriptions expire in ~3 days; nothing renews them automatically. Add a renewal job — this
project's `MeetingWorkflow.run_forever()` poller pattern is directly reusable for the loop shape:

```python
def renew_subscription(subscription_id: str, access_token: str) -> None:
    requests.patch(
        f"https://graph.microsoft.com/v1.0/subscriptions/{subscription_id}",
        headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
        json={"expirationDateTime": "<now + ~3 days, ISO-8601>"},
        timeout=15,
    ).raise_for_status()
```

Run this on a schedule comfortably inside the 3-day window (e.g. daily) — a systemd timer /
launchd job (this project already has `deploy/launchd/com.vexa-poc.webhook-server.plist` as a
pattern to copy) or a background thread in the same process as the webhook receiver.

**Recommended addition:** also set `lifecycleNotificationUrl` on the subscription (same validation
handshake as `notificationUrl`) to get an explicit warning notification before the access token or
subscription actually expires, instead of relying solely on the renewal job never missing a run.

## Step 10 — Testing checklist before treating this as done

- [ ] Validation handshake succeeds on subscription creation (Step 7 returns `201`, not `400`).
- [ ] A newly created Teams meeting on the watched calendar triggers a notification within
      seconds.
- [ ] A non-Teams event (e.g. a Zoom link, or no online meeting at all) is correctly ignored.
- [ ] `clientState` mismatch is rejected/ignored, not silently trusted.
- [ ] The 404-on-immediate-GET race (Step 5's eventual-consistency handling) doesn't crash the
      handler — confirm by creating a meeting and checking logs for a graceful skip-and-retry if it
      happens.
- [ ] Renewal job actually extends `expirationDateTime` before the ~3-day window closes — verify by
      checking the subscription's expiry via `GET /subscriptions/{id}` after a renewal run.
- [ ] Endpoint responds within Graph's timeouts (3s normal, 10s on retry) — slow endpoints get
      throttled per Graph's documented rules.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `400` on `POST /subscriptions`, mentions validation | Endpoint not reachable, wrong content type on the validation echo, or token not returned as plain-text/URL-decoded. |
| `403` on `POST /subscriptions` | Admin consent wasn't actually granted for `Calendars.Read`, or you're using delegated instead of application permissions. |
| Notifications never arrive after a successful `201` | Check the subscription hasn't silently expired (`GET /subscriptions/{id}`); check firewall/tunnel is still up. |
| Follow-up `GET` on the event 404s every time, not just occasionally | `resource` in the subscription doesn't match the token's permission scope, or the event was deleted/moved before the fetch. |
| Meeting isn't recognized as a Teams meeting | Check `isOnlineMeeting` and `onlineMeetingProvider` on the fetched event directly — some calendar entries have a Teams link in the body/location instead of the structured `onlineMeeting` field, which this filter won't catch (a known gap worth deciding whether to handle). |

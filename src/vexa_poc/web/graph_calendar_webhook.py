"""
GraphCalendarWebhook -- receiver + subscription manager for Microsoft Graph calendar
change-notification webhooks. Watches specific users' calendars (GRAPH_WATCHED_CALENDARS) for new
or updated Teams meetings and calls VexaClient.plan_meeting() automatically -- the same call
/vexa-plan already makes, just triggered by the calendar instead of a person. See
docs/microsoft-graph-calendar-webhook-setup.md for the full Entra ID app-registration walkthrough
and design rationale; this module is the implementation that doc's Step 5 sketched.

Three moving pieces, all in this one process:
  1. HTTP receiver -- handles Graph's validation handshake (echoes the plaintext token) and real
     change notifications (clientState-checked, processed off the request thread, same "ack fast,
     do the real work on a background thread" pattern as webhook_server.py).
  2. Subscription bootstrap -- on startup, ensures one subscription per GRAPH_WATCHED_CALENDARS
     entry exists (reusing a still-valid one from local state rather than creating a duplicate
     every restart -- Graph doesn't dedupe these for you).
  3. Renewal loop -- a background thread that extends every subscription's expirationDateTime
     well before Graph's ~3-day cap, so this never silently goes dark.

Deliberately NOT handled here (see the setup doc's "Follow-up, not in v1" note): changeType
"deleted" / auto-cancelling a planned meeting when its calendar event is removed. Only
"created,updated" is subscribed.

Run it:

    python -m vexa_poc.web.graph_calendar_webhook
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests

from ..core.settings import REPO_ROOT, Settings
from ..core.exceptions import VexaAPIError
from ..vexa.api_client import VexaClient

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
_TOKEN_URL_TMPL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"

# Calendar-event subscriptions cap at ~4230 minutes; stay comfortably under that and renew with a
# wide safety margin rather than cutting it close to Graph's own limit.
_SUBSCRIPTION_LIFETIME = timedelta(minutes=4000)
_RENEW_WHEN_UNDER = timedelta(hours=12)
_RENEWAL_LOOP_INTERVAL_SECONDS = 3600  # hourly is plenty relative to a multi-day expiry

_DEFAULT_SUBSCRIPTIONS_STATE_PATH = REPO_ROOT / "config" / "graph_subscriptions.json"


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


class _SubscriptionStore:
    """Tiny local JSON file mapping watched email -> {subscription_id, expires_at}. Exists purely
    so a restart reuses/renews existing subscriptions instead of creating duplicates every time --
    Graph happily accepts multiple subscriptions on the same resource, it just means duplicate
    notifications forever if this process forgets what it already created."""

    def __init__(self, path: Path = _DEFAULT_SUBSCRIPTIONS_STATE_PATH):
        self.path = path

    def load(self) -> dict:
        if not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text())
        except (json.JSONDecodeError, OSError):
            return {}

    def save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, indent=2))


class _GraphToken:
    """Caches the client-credentials access token in memory, refreshing a little before it
    actually expires -- avoids a token fetch on every single notification."""

    def __init__(self, settings: Settings):
        self._settings = settings
        self._token: str | None = None
        self._expires_at: datetime = datetime.min.replace(tzinfo=timezone.utc)

    def get(self) -> str:
        if self._token and datetime.now(timezone.utc) < self._expires_at - timedelta(minutes=5):
            return self._token
        resp = requests.post(
            _TOKEN_URL_TMPL.format(tenant=self._settings.graph_tenant_id),
            data={
                "client_id": self._settings.graph_client_id,
                "client_secret": self._settings.graph_client_secret,
                "scope": "https://graph.microsoft.com/.default",
                "grant_type": "client_credentials",
            },
            timeout=15,
        )
        resp.raise_for_status()
        body = resp.json()
        self._token = body["access_token"]
        self._expires_at = datetime.now(timezone.utc) + timedelta(seconds=int(body.get("expires_in", 3600)))
        return self._token


class _GraphWebhookHandler(BaseHTTPRequestHandler):
    """Bridges into the owning GraphCalendarWebhook via self.server.owner, same pattern
    webhook_server.py uses to get real state into the stdlib's per-request handler instances."""

    def log_message(self, fmt, *args) -> None:  # quieter default logging
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    @property
    def owner(self) -> "GraphCalendarWebhook":
        return self.server.owner  # type: ignore[attr-defined]

    def do_GET(self) -> None:
        body = b"ok\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        owner = self.owner
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != owner.settings.graph_webhook_path:
            self.send_response(404)
            self.end_headers()
            return

        # 1. Validation handshake -- Graph sends this synchronously when a subscription is
        # created, and requires the *URL-decoded* token echoed back as plain text within 10s.
        query = urllib.parse.parse_qs(parsed.query)
        if "validationToken" in query:
            token = urllib.parse.unquote(query["validationToken"][0])
            body = token.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            print(f"[graph_webhook] validation handshake answered ({len(body)} bytes)")
            return

        # 2. Real notification(s) -- ack fast (Graph throttles/drops slow endpoints), process on a
        # background thread.
        length = int(self.headers.get("Content-Length", 0))
        raw_body = self.rfile.read(length) if length else b""
        self.send_response(202)
        self.end_headers()

        try:
            payload = json.loads(raw_body.decode() or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            print(f"[graph_webhook] could not parse notification body: {exc!r}")
            return

        for notification in payload.get("value", []):
            client_state = notification.get("clientState")
            if client_state != owner.settings.graph_client_state:
                print(f"[graph_webhook] clientState mismatch (got {client_state!r}), ignoring notification")
                continue
            threading.Thread(target=owner.handle_notification, args=(notification,), daemon=True).start()


class GraphCalendarWebhook:
    def __init__(self, settings: Settings, client: VexaClient, store: _SubscriptionStore | None = None):
        if not (settings.graph_tenant_id and settings.graph_client_id and settings.graph_client_secret):
            raise RuntimeError(
                "GRAPH_TENANT_ID / GRAPH_CLIENT_ID / GRAPH_CLIENT_SECRET must all be set (see "
                "docs/microsoft-graph-calendar-webhook-setup.md and config/.env.example)"
            )
        if not settings.graph_client_state:
            raise RuntimeError(
                "GRAPH_CLIENT_STATE must be set -- generate one with "
                "`python -c \"import secrets; print(secrets.token_urlsafe(32))\"` and put it in config/.env"
            )
        if not settings.graph_watched_calendars:
            raise RuntimeError("GRAPH_WATCHED_CALENDARS must list at least one email (comma-separated)")
        if not settings.graph_webhook_public_url:
            raise RuntimeError(
                "GRAPH_WEBHOOK_PUBLIC_URL must be set to a publicly reachable HTTPS URL -- see the "
                "setup doc's Step 6 (a tunnel while testing, a stable host for real use)"
            )
        self.settings = settings
        self.client = client
        self.store = store or _SubscriptionStore()
        self._token = _GraphToken(settings)

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> "GraphCalendarWebhook":
        settings = settings or Settings.load()
        return cls(settings, VexaClient.from_settings(settings))

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._token.get()}", "Content-Type": "application/json"}

    # -- subscription lifecycle -------------------------------------------------------------

    def ensure_subscriptions(self) -> None:
        """Create (or confirm-still-valid) one subscription per watched calendar. Safe to call on
        every process start -- reuses a still-live subscription id from local state instead of
        creating a duplicate."""
        state = self.store.load()
        changed = False
        for email in self.settings.graph_watched_calendars:
            entry = state.get(email)
            if entry and self._subscription_still_valid(entry.get("subscription_id")):
                print(f"[graph_webhook] reusing existing subscription for {email} ({entry['subscription_id']})")
                continue
            subscription = self._create_subscription(email)
            state[email] = {
                "subscription_id": subscription["id"],
                "expires_at": subscription["expirationDateTime"],
            }
            changed = True
            print(f"[graph_webhook] created subscription for {email} ({subscription['id']}, expires {subscription['expirationDateTime']})")
        if changed:
            self.store.save(state)

    def _subscription_still_valid(self, subscription_id: str | None) -> bool:
        if not subscription_id:
            return False
        resp = requests.get(f"{GRAPH_BASE}/subscriptions/{subscription_id}", headers=self._headers(), timeout=15)
        return resp.status_code == 200

    def _create_subscription(self, email: str) -> dict:
        expiration = datetime.now(timezone.utc) + _SUBSCRIPTION_LIFETIME
        payload = {
            "changeType": "created,updated",
            "notificationUrl": self.settings.graph_webhook_public_url,
            "resource": f"/users/{email}/events",
            "expirationDateTime": _iso_z(expiration),
            "clientState": self.settings.graph_client_state,
        }
        resp = requests.post(f"{GRAPH_BASE}/subscriptions", headers=self._headers(), json=payload, timeout=30)
        if not resp.ok:
            raise RuntimeError(f"failed to create subscription for {email}: {resp.status_code} {resp.text}")
        return resp.json()

    def renew_all(self) -> None:
        """Extend expirationDateTime for every subscription due to expire soon. Meant to run on a
        loop well inside the ~3-day cap -- see serve_forever()."""
        state = self.store.load()
        changed = False
        for email, entry in state.items():
            subscription_id = entry.get("subscription_id")
            expires_at = entry.get("expires_at")
            if not subscription_id or not expires_at:
                continue
            try:
                expiry = datetime.strptime(expires_at, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
            except ValueError:
                expiry = datetime.now(timezone.utc)  # force a renewal if the stored value is unparseable
            if expiry - datetime.now(timezone.utc) > _RENEW_WHEN_UNDER:
                continue
            new_expiration = datetime.now(timezone.utc) + _SUBSCRIPTION_LIFETIME
            resp = requests.patch(
                f"{GRAPH_BASE}/subscriptions/{subscription_id}",
                headers=self._headers(),
                json={"expirationDateTime": _iso_z(new_expiration)},
                timeout=15,
            )
            if resp.ok:
                entry["expires_at"] = resp.json()["expirationDateTime"]
                changed = True
                print(f"[graph_webhook] renewed subscription for {email} -> {entry['expires_at']}")
            else:
                print(f"[graph_webhook] renewal failed for {email} ({subscription_id}): {resp.status_code} {resp.text} -- will retry next cycle", file=sys.stderr)
        if changed:
            self.store.save(state)

    def _renewal_loop(self) -> None:
        while True:
            time.sleep(_RENEWAL_LOOP_INTERVAL_SECONDS)
            try:
                self.renew_all()
            except Exception as exc:  # noqa: BLE001 -- one bad cycle must not kill the loop
                print(f"[graph_webhook] renewal cycle raised {exc!r}, will retry next cycle", file=sys.stderr)

    # -- notification handling ---------------------------------------------------------------

    def handle_notification(self, notification: dict) -> None:
        resource = notification.get("resource")  # e.g. "Users/{id}/Events/{event_id}"
        if not resource:
            return
        resp = requests.get(
            f"{GRAPH_BASE}/{resource}",
            headers={**self._headers(), "Prefer": 'outlook.timezone="UTC"'},
            timeout=15,
        )
        if resp.status_code == 404:
            # Notification payloads are minimal by design; the immediate follow-up GET can race
            # eventual consistency. Same "nudge, then verify, tolerate a miss" pattern used
            # elsewhere in this project's webhook handling.
            print(f"[graph_webhook] event {resource} not found yet (eventual consistency), skipping")
            return
        if not resp.ok:
            print(f"[graph_webhook] fetch failed for {resource}: {resp.status_code} {resp.text}", file=sys.stderr)
            return
        event = resp.json()

        if not event.get("isOnlineMeeting") or event.get("onlineMeetingProvider") != "teamsForBusiness":
            return  # not a Teams meeting -- ignore
        if event.get("isCancelled"):
            return  # deletions aren't handled here -- see module docstring

        join_url = (event.get("onlineMeeting") or {}).get("joinUrl")
        start = (event.get("start") or {}).get("dateTime")
        if not join_url or not start:
            print(f"[graph_webhook] event {resource} missing joinUrl/start, skipping")
            return
        scheduled_at = start if start.endswith("Z") else f"{start}Z"

        try:
            meeting = self.client.plan_meeting(
                meeting_url=join_url,
                scheduled_at=scheduled_at,
                title=event.get("subject") or "Untitled meeting",
            )
            print(f"[graph_webhook] auto-planned {event.get('subject')!r} -> {meeting.id} ({join_url})")
        except VexaAPIError as exc:
            if exc.status_code == 409:
                print(f"[graph_webhook] {event.get('subject')!r} already planned, nothing to do")
            else:
                print(f"[graph_webhook] plan_meeting failed for {event.get('subject')!r}: {exc}", file=sys.stderr)

    # -- serving ------------------------------------------------------------------------------

    def serve_forever(self) -> None:
        # Bind and start accepting connections FIRST. Graph's subscription-validation handshake
        # requires this receiver to already be reachable, so calling ensure_subscriptions() before
        # the socket is listening is guaranteed to fail against a fresh/unproven public URL (e.g.
        # a cloudflared tunnel that just came up) -- it's not just unnecessary ordering, it's
        # actively backwards.
        server = ThreadingHTTPServer(("0.0.0.0", self.settings.graph_webhook_port), _GraphWebhookHandler)
        server.owner = self  # type: ignore[attr-defined]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        print(
            f"[graph_webhook] listening on 0.0.0.0:{self.settings.graph_webhook_port}"
            f"{self.settings.graph_webhook_path} -- watching {', '.join(self.settings.graph_watched_calendars)}"
        )

        try:
            self.ensure_subscriptions()
        except RuntimeError as exc:
            print(f"[graph_webhook] initial subscription creation failed: {exc}", file=sys.stderr)
            print(
                "[graph_webhook] receiver stays up regardless -- fix GRAPH_WEBHOOK_PUBLIC_URL and "
                "restart, or wait for the next renewal-loop pass",
                file=sys.stderr,
            )

        threading.Thread(target=self._renewal_loop, daemon=True).start()

        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass


def main() -> None:
    GraphCalendarWebhook.from_settings().serve_forever()


if __name__ == "__main__":
    main()

"""
WebhookServer -- receiver for Vexa's user-configurable webhook (PUT /user/webhook), a fast-path
addition to MeetingWorkflow's outcome-reporting poller, NOT a replacement for it.

Why not a replacement: Vexa's own roadmap docs (docs.vexa.ai/roadmap/status -- "User webhooks"
row) are explicit that this feature is "built + module-tested" but "never fired against a real
external receiver... treat as untested until a live delivery is proven." Nothing about the
delivery mechanics is publicly documented either -- the registration endpoint, field names, and
even whether webhook_events wants a list or a dict were all reverse-engineered empirically against
a live self-hosted stack, and the exact HTTP-level signing scheme is still unconfirmed. Given all
of that, this receiver is built to fail SAFE: an unrecognized payload shape, a missing/mismatched
signature, or this whole process being down, all degrade to "the regular poll in meeting_workflow
catches it instead" -- never to a lost outcome report.

What was empirically confirmed against a live self-hosted stack (docs.vexa.ai documents none of
this): GET/PUT /user/webhook exist; PUT body fields are webhook_url (str), webhook_secret (str),
webhook_events (a DICT like {"meeting.completed": true}, NOT a list -- a list gets a 422).

What is NOT confirmed: the exact payload shape of a meeting.completed delivery to a USER webhook,
and the signature header name/scheme -- this receiver checks a handful of plausible header names
and treats a MISSING recognized header as "can't verify, log loudly and process anyway" rather
than reject (the header name itself is a guess); a PRESENT header that fails to verify against
WEBHOOK_SECRET *is* rejected (401).

Deployment note: if your Vexa stack runs in Docker, "localhost" inside its containers is NOT this
host machine's localhost -- point WEBHOOK_PUBLIC_URL at http://host.docker.internal:<port><path>.

Run it:

    python -m vexa_poc.web.webhook_server
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import certifi

os.environ.setdefault("SSL_CERT_FILE", certifi.where())

from ..workflow.meeting_workflow import MeetingWorkflow
from ..core.settings import Settings

# Guesses, not confirmed -- see module docstring. Checked in order; first one present wins.
_SIGNATURE_HEADER_CANDIDATES = ("X-Vexa-Signature", "X-Webhook-Signature", "X-Signature", "X-Hub-Signature-256")


def _verify_signature(secret: str | None, headers, raw_body: bytes) -> bool | None:
    """True: a recognized signature header was present and matched. False: one was present and
    did NOT match (reject). None: no recognized header found -- can't verify either way."""
    if not secret:
        return None
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    for header in _SIGNATURE_HEADER_CANDIDATES:
        value = headers.get(header)
        if not value:
            continue
        candidate = value.split("=", 1)[-1].strip()  # tolerate "sha256=<hex>"-style prefixes
        return hmac.compare_digest(candidate, expected)
    return None


def _extract_meeting_ids(payload) -> tuple[str | None, str | None]:
    """Best-effort (meeting_id, native_meeting_id) extraction from an unconfirmed payload shape --
    checks several plausible nesting locations. (None, None) if nothing recognizable is found."""
    if not isinstance(payload, dict):
        return None, None
    data = payload.get("data", payload)
    if not isinstance(data, dict):
        data = {}
    meeting = data.get("meeting", data)
    if not isinstance(meeting, dict):
        meeting = {}
    meeting_id = meeting.get("id") or meeting.get("meeting_id") or data.get("meeting_id") or payload.get("meeting_id")
    native_id = meeting.get("native_meeting_id") or data.get("native_meeting_id") or payload.get("native_meeting_id")
    return (
        str(meeting_id) if meeting_id is not None else None,
        str(native_id) if native_id is not None else None,
    )


class _WebhookRequestHandler(BaseHTTPRequestHandler):
    """Talks to the owning WebhookServer via `self.server.webhook_server` -- the standard way to
    bridge state into BaseHTTPRequestHandler, which the stdlib always instantiates per-request."""

    def log_message(self, fmt, *args) -> None:  # quieter default logging
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    @property
    def owner(self) -> "WebhookServer":
        return self.server.webhook_server  # type: ignore[attr-defined]

    def do_GET(self) -> None:
        # Simple reachability check -- handy for confirming WEBHOOK_PUBLIC_URL actually reaches
        # this process, without waiting for a real meeting to complete.
        body = b"ok\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        owner = self.owner
        if self.path.split("?", 1)[0] != owner.settings.webhook_path:
            self.send_response(404)
            self.end_headers()
            return

        length = int(self.headers.get("Content-Length", 0))
        raw_body = self.rfile.read(length) if length else b""

        # Always logged, regardless of verification outcome -- the primary way to ever discover
        # the real signature header/payload shape (see module docstring).
        header_dump = dict(self.headers.items())
        print(f"[webhook_server] POST {self.path} headers={header_dump!r} body={raw_body[:2000]!r}")

        verified = _verify_signature(owner.settings.webhook_secret, self.headers, raw_body)
        if verified is False:
            print("[webhook_server] signature header present but did NOT match WEBHOOK_SECRET -- rejecting")
            self.send_response(401)
            self.end_headers()
            return
        if verified is None:
            print("[webhook_server] no recognized signature header found -- processing anyway (unconfirmed scheme)")

        try:
            payload = json.loads(raw_body.decode() or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            print(f"[webhook_server] could not parse body as JSON: {exc!r}")
            self.send_response(400)
            self.end_headers()
            return

        event_type = (payload.get("event") or payload.get("type") or "") if isinstance(payload, dict) else ""
        meeting_id, native_id = _extract_meeting_ids(payload)
        print(f"[webhook_server] event={event_type!r} meeting_id={meeting_id!r} native_id={native_id!r} verified={verified}")

        if meeting_id or native_id:
            # Off the request-handling thread -- resolving + reporting makes a couple of Vexa API
            # calls plus a Slack post, no reason to hold the HTTP response open for that.
            threading.Thread(target=owner.handle_meeting_completed, args=(meeting_id, native_id), daemon=True).start()

        # Ack fast regardless -- Vexa's delivery/retry behavior for a slow or non-2xx response
        # isn't documented either, no reason to risk triggering retries by being slow here.
        self.send_response(200)
        self.end_headers()


class WebhookServer:
    def __init__(self, settings: Settings, workflow: MeetingWorkflow):
        self.settings = settings
        self.workflow = workflow
        self._http_server: ThreadingHTTPServer | None = None

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> "WebhookServer":
        settings = settings or Settings.load(require_slack=True)
        return cls(settings, MeetingWorkflow.from_settings(settings))

    def register_webhook(self) -> None:
        if not self.settings.webhook_public_url or not self.settings.webhook_secret:
            print(
                "[webhook_server] WEBHOOK_PUBLIC_URL and/or WEBHOOK_SECRET not set in config/.env -- "
                "skipping auto-registration. Set both (see .env.example) or register manually via "
                "PUT /user/webhook if you want this receiver to actually get traffic."
            )
            return
        try:
            self.workflow.client.set_webhook(self.settings.webhook_public_url, self.settings.webhook_secret, {"meeting.completed": True})
            print(f"[webhook_server] registered webhook -> {self.settings.webhook_public_url} (event: meeting.completed)")
        except Exception as exc:  # noqa: BLE001 -- registration failing must not stop the receiver from running
            print(f"[webhook_server] could not register webhook (will still listen): {exc!r}", file=sys.stderr)

    def handle_meeting_completed(self, meeting_id: str | None, native_id: str | None) -> None:
        resolved_id = meeting_id
        if resolved_id is None and native_id:
            try:
                found = self.workflow.client.find_meeting_by_native_id(native_id)
                resolved_id = found.id if found else None
            except Exception as exc:  # noqa: BLE001
                print(f"[webhook_server] could not resolve native id {native_id}: {exc!r}", file=sys.stderr)
        if resolved_id is None:
            print(f"[webhook_server] could not resolve any meeting id from payload (native_id={native_id!r}), skipping")
            return
        self.workflow.check_and_report_outcome_now(resolved_id)

    def serve_forever(self) -> None:
        self.register_webhook()
        self._http_server = ThreadingHTTPServer(("0.0.0.0", self.settings.webhook_port), _WebhookRequestHandler)
        self._http_server.webhook_server = self  # type: ignore[attr-defined]  -- bridges into the Handler, see its docstring
        print(
            f"[webhook_server] listening on 0.0.0.0:{self.settings.webhook_port}{self.settings.webhook_path} -- "
            f"fast-path outcome reporting; the poller keeps running as the fallback (Ctrl+C to stop)"
        )
        try:
            self._http_server.serve_forever()
        except KeyboardInterrupt:
            pass


def main() -> None:
    WebhookServer.from_settings().serve_forever()


if __name__ == "__main__":
    main()

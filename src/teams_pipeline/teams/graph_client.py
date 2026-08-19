"""
TeamsGraphClient -- thin wrapper around the Microsoft Graph calls this project's Teams poller
needs: read new channel messages, post a message, best-effort edit one already posted.

Auth is the OAuth2 client-credentials flow (app-only, no signed-in user) via MSAL -- the same
pattern the (currently shelved) calendar webhook used against the Graph calendar API, just against
a different set of Application permissions:
  - ChannelMessage.Read.All  -- read the channel's messages (delta query)
  - ChannelMessage.Send      -- post new messages
  - Channel.ReadBasic.All / Team.ReadBasic.All -- resolve the channel at all

All four need admin consent in the Azure AD app registration (Application permissions, not
Delegated -- there's no signed-in user in this flow) before any of this works. Note this is
UNVERIFIED against a real tenant -- ChannelMessage.Send's app-only behavior specifically is worth
confirming live early (Graph has, at various points, restricted app-only posting to certain
message types); if POST fails with a permissions-shaped 403, that's the first thing to check.

Editing a message the app itself posted (PATCH .../messages/{id}) is used for "update this status
in place" (e.g. turning a dispatch confirmation into the final outcome) -- also unverified; if it
turns out Graph doesn't allow it for this app/message type, update_message() should be treated as
best-effort and callers should fall back to posting a new message instead (see workflow.py).
"""

from __future__ import annotations

import time

import requests
from msal import ConfidentialClientApplication

_GRAPH_BASE = "https://graph.microsoft.com/v1.0"
_SCOPE = ["https://graph.microsoft.com/.default"]


class TeamsGraphError(RuntimeError):
    pass


class TeamsGraphClient:
    def __init__(self, tenant_id: str, client_id: str, client_secret: str, team_id: str, channel_id: str, timeout: float = 15.0):
        self._team_id = team_id
        self._channel_id = channel_id
        self._timeout = timeout
        self._app = ConfidentialClientApplication(
            client_id, authority=f"https://login.microsoftonline.com/{tenant_id}", client_credential=client_secret
        )
        self._token: str | None = None
        self._token_expires_at: float = 0.0

    def _token_header(self) -> dict:
        if not self._token or time.monotonic() >= self._token_expires_at:
            result = self._app.acquire_token_for_client(scopes=_SCOPE)
            if "access_token" not in result:
                raise TeamsGraphError(f"could not acquire Graph token: {result.get('error_description', result)}")
            self._token = result["access_token"]
            # expires_in has some slack built in already; shave another 60s to be safe.
            self._token_expires_at = time.monotonic() + result.get("expires_in", 3600) - 60
        return {"Authorization": f"Bearer {self._token}"}

    def _request(self, method: str, url: str, **kwargs) -> requests.Response:
        headers = {**self._token_header(), **kwargs.pop("headers", {})}
        try:
            response = requests.request(method, url, headers=headers, timeout=self._timeout, **kwargs)
            response.raise_for_status()
        except requests.HTTPError as exc:
            body = exc.response.text if exc.response is not None else ""
            raise TeamsGraphError(f"{method} {url} failed: {exc} -- {body}") from exc
        except requests.RequestException as exc:
            raise TeamsGraphError(f"{method} {url} failed: {exc}") from exc
        return response

    # -- reading ------------------------------------------------------------------------------

    def poll_new_messages(self, delta_link: str | None) -> tuple[list[dict], str]:
        """Returns (new_messages, new_delta_link). First call ever (delta_link=None) returns the
        channel's full message history -- callers should typically discard that first batch (see
        workflow.py) rather than treat pre-existing messages as fresh commands."""
        url = delta_link or f"{_GRAPH_BASE}/teams/{self._team_id}/channels/{self._channel_id}/messages/delta"
        messages: list[dict] = []
        next_delta_link: str | None = None
        while url:
            data = self._request("GET", url).json()
            messages.extend(data.get("value", []))
            url = data.get("@odata.nextLink")
            if not url:
                next_delta_link = data.get("@odata.deltaLink")
        return messages, next_delta_link or delta_link or ""

    # -- writing ------------------------------------------------------------------------------

    def post_message(self, html_body: str) -> str:
        """Returns the new message's id -- callers keep this if they'll want to edit it later
        (see update_message)."""
        url = f"{_GRAPH_BASE}/teams/{self._team_id}/channels/{self._channel_id}/messages"
        payload = {"body": {"contentType": "html", "content": html_body}}
        response = self._request("POST", url, json=payload)
        return response.json()["id"]

    def update_message(self, message_id: str, html_body: str) -> None:
        """Best-effort -- see module docstring. Raises TeamsGraphError on failure; callers should
        catch it and fall back to post_message()."""
        url = f"{_GRAPH_BASE}/teams/{self._team_id}/channels/{self._channel_id}/messages/{message_id}"
        payload = {"body": {"contentType": "html", "content": html_body}}
        self._request("PATCH", url, json=payload)

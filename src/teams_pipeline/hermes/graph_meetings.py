"""
GraphMeetingsClient -- resolves a finished Teams meeting's recording via Microsoft Graph, for the
"organizer manually clicks Record in the Teams meeting" capture model (see teams/workflow.py's
module docstring).

Same MSAL client-credentials auth pattern as teams/graph_client.py (Teams channel messaging) and
the earlier Graph-calendar-webhook work -- app-only, no signed-in user -- but against a different,
larger set of Application permissions, ALL requiring admin consent in the Azure AD app
registration:

  - Calendars.Read                    -- find meetings that happened, on the organizer's calendar.
  - OnlineMeetings.Read.All           -- resolve a calendar event's joinUrl -> the onlineMeeting
                                          object recordings hang off of.
  - OnlineMeetingRecording.Read.All   -- list/download the raw recording.

These are user-scoped resources even under app-only auth -- every call below is against
/users/{organizer_user_id}/..., not a tenant-wide listing. Settings.teams_organizer_user_id is
whichever mailbox/user's calendar+meetings to watch (the person who'll actually click Record).

Deliberately does NOT need OnlineMeetingTranscript.Read.All -- Teams' own native transcription is
not used at all (see teams/workflow.py's module docstring); transcription always runs through this
project's own ASR (hermes/pipeline.py's transcribe_fn) against the raw recording, so this client
never lists or reads a transcript.

Deliberately does NOT need CallRecords.Read.All either -- that's a separate permission for the
Call Records analytics API (call quality/reliability reporting), unrelated to reading a meeting's
own recording content.

Note this is UNVERIFIED against a real tenant, same caveat as graph_client.py -- these endpoints
are worth confirming live early.
"""

from __future__ import annotations

import time
from typing import Iterator

import requests
from msal import ConfidentialClientApplication

_GRAPH_BASE = "https://graph.microsoft.com/v1.0"
_SCOPE = ["https://graph.microsoft.com/.default"]


class GraphMeetingsError(RuntimeError):
    pass


class GraphMeetingsClient:
    def __init__(self, tenant_id: str, client_id: str, client_secret: str, organizer_user_id: str, timeout: float = 30.0):
        self._user_id = organizer_user_id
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
                raise GraphMeetingsError(f"could not acquire Graph token: {result.get('error_description', result)}")
            self._token = result["access_token"]
            self._token_expires_at = time.monotonic() + result.get("expires_in", 3600) - 60
        return {"Authorization": f"Bearer {self._token}"}

    def _request(self, method: str, url: str, **kwargs) -> requests.Response:
        headers = {**self._token_header(), **kwargs.pop("headers", {})}
        try:
            response = requests.request(method, url, headers=headers, timeout=self._timeout, **kwargs)
            response.raise_for_status()
        except requests.HTTPError as exc:
            body = exc.response.text if exc.response is not None else ""
            raise GraphMeetingsError(f"{method} {url} failed: {exc} -- {body}") from exc
        except requests.RequestException as exc:
            raise GraphMeetingsError(f"{method} {url} failed: {exc}") from exc
        return response

    # -- calendar -----------------------------------------------------------------------------

    def list_calendar_events(self, start_iso: str, end_iso: str) -> list[dict]:
        """GET /users/{id}/calendarView -- every event (Teams or not) in [start_iso, end_iso).
        Callers filter for events that actually carry an onlineMeeting join URL and have ended."""
        url = f"{_GRAPH_BASE}/users/{self._user_id}/calendarView"
        params = {"startDateTime": start_iso, "endDateTime": end_iso, "$top": "100"}
        events: list[dict] = []
        while url:
            data = self._request("GET", url, params=params).json()
            events.extend(data.get("value", []))
            url = data.get("@odata.nextLink")
            params = None  # nextLink already carries the full query string
        return events

    # -- online meeting resolution --------------------------------------------------------------

    def find_online_meeting(self, join_web_url: str) -> dict | None:
        """GET /users/{id}/onlineMeetings?$filter=JoinWebUrl eq '...' -- the documented way to go
        from a calendar event's joinUrl to the onlineMeeting object recordings hang off of.
        Returns None if Teams hasn't created the onlineMeeting record yet (can lag behind the
        calendar event slightly) -- caller should just retry next poll tick."""
        url = f"{_GRAPH_BASE}/users/{self._user_id}/onlineMeetings"
        params = {"$filter": f"JoinWebUrl eq '{join_web_url}'"}
        data = self._request("GET", url, params=params).json()
        rows = data.get("value") or []
        return rows[0] if rows else None

    # -- recordings ------------------------------------------------------------------------------

    def list_recordings(self, online_meeting_id: str) -> list[dict]:
        url = f"{_GRAPH_BASE}/users/{self._user_id}/onlineMeetings/{online_meeting_id}/recordings"
        data = self._request("GET", url).json()
        return data.get("value") or []

    def iter_recording_content(self, online_meeting_id: str, recording_id: str) -> Iterator[bytes]:
        url = (
            f"{_GRAPH_BASE}/users/{self._user_id}/onlineMeetings/{online_meeting_id}"
            f"/recordings/{recording_id}/content"
        )
        headers = self._token_header()
        try:
            response = requests.get(url, headers=headers, timeout=120, stream=True)
            response.raise_for_status()
        except requests.HTTPError as exc:
            raise GraphMeetingsError(f"GET {url} failed: {exc}") from exc
        except requests.RequestException as exc:
            raise GraphMeetingsError(f"GET {url} failed: {exc}") from exc
        return response.iter_content(chunk_size=1 << 16)

"""
VexaClient -- the object-oriented REST client for this project's self-hosted Vexa stack. Every
script and every piece of the Slack workflow goes through this one class instead of shelling out
to curl or hand-rolling urllib calls -- one place that knows the API's actual shapes/quirks.

Dispatch is ALWAYS the direct POST /bots call (dispatch_bot(), below), with transcribe_enabled=False
and recording_enabled=True set explicitly -- never POST /meetings + auto_join. That's a deliberate
scar from this project's own debugging history: Vexa's scheduled-meeting auto-join sweep repeatedly
resolved those two flags wrong regardless of what this stack's own .env said (observed
recording_enabled=false / transcribe_enabled=true on a swept meeting despite explicit overrides on
the plan, and despite TRANSCRIBE_ENABLED=false being set on the stack). Meetings are still *planned*
ahead of time via plan_meeting()/the planner UI, with auto_join explicitly false, purely so
list_scheduled_meetings() has a link + time to find -- Vexa's own sweep never actually touches them.
"""

from __future__ import annotations

import requests

from ..core.exceptions import VexaAPIError
from ..core.models import BotDispatchResult, Meeting, MeetingOutcome, Recording
from ..core.settings import Settings

_LIST_PAGE_LIMIT = 100  # Vexa's own hard cap on GET /meetings' limit param (a 422 above this).
_TERMINAL_STATUSES = ("completed", "failed")


class VexaClient:
    """Thin, typed wrapper around one self-hosted Vexa deployment's REST API."""

    def __init__(self, base_url: str, api_key: str, bot_name: str = "Vexa", timeout: float = 15.0):
        self._base_url = base_url.rstrip("/")
        self.bot_name = bot_name
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers.update({"X-API-Key": api_key})

    @classmethod
    def from_settings(cls, settings: Settings) -> "VexaClient":
        return cls(base_url=settings.vexa_api_base, api_key=settings.vexa_api_key, bot_name=settings.vexa_bot_name)

    def __repr__(self) -> str:  # pragma: no cover -- cosmetic
        return f"VexaClient(base_url={self._base_url!r})"

    # -- low-level request helper -------------------------------------------------

    def _request(self, method: str, path: str, **kwargs) -> requests.Response:
        url = f"{self._base_url}{path}"
        try:
            response = self._session.request(method, url, timeout=self.timeout, **kwargs)
            response.raise_for_status()
        except requests.HTTPError as exc:
            raise VexaAPIError(
                f"{method} {path} failed: {exc}",
                status_code=exc.response.status_code if exc.response is not None else None,
                response_body=exc.response.text if exc.response is not None else None,
            ) from exc
        except requests.RequestException as exc:
            raise VexaAPIError(f"{method} {path} failed: {exc}") from exc
        return response

    def _get_json(self, path: str, **kwargs):
        return self._request("GET", path, **kwargs).json()

    # -- meetings -------------------------------------------------------------------

    def list_meetings(self, limit: int = _LIST_PAGE_LIMIT) -> list[Meeting]:
        """GET /meetings. Explicit high limit -- the endpoint defaults to a 50-row page with no
        limit param, which silently drops newer/older rows (undocumented sort order) once a stack
        has accumulated more than that from real use/testing."""
        data = self._get_json("/meetings", params={"limit": limit})
        rows = data.get("meetings", data if isinstance(data, list) else [])
        return [Meeting.from_api(row) for row in rows]

    def list_scheduled_meetings(self) -> list[Meeting]:
        """Every meeting currently in status == "scheduled" -- planned but not yet dispatched.
        Vexa's own auto-join sweep is never relied on here (see module docstring), so this is the
        honest "still waiting to be sent" set."""
        return [m for m in self.list_meetings() if m.status == "scheduled"]

    def get_meeting(self, meeting_id) -> Meeting:
        return Meeting.from_api(self._get_json(f"/meetings/{meeting_id}"))

    def find_meeting_by_native_id(self, native_meeting_id: str) -> Meeting | None:
        """Resolve a platform's own meeting id (the Teams/Meet/Zoom id) back to Vexa's internal
        meeting record. GET /meetings/{platform}/{native_meeting_id} isn't a real lookup route
        (only PATCH/DELETE support that key), so this pages through the full list client-side --
        fine at this project's scale. Falls back to a substring match either direction if no exact
        match is found -- Slack has been observed reformatting long all-digit tokens in message
        text before an app_mention handler ever sees them, which can drop/alter a character.
        Picks the most recently updated match if more than one shares a native id (e.g. an old
        record plus a replan)."""
        needle = str(native_meeting_id)
        meetings = self.list_meetings()
        matches = [m for m in meetings if m.native_meeting_id == needle]
        if not matches:
            matches = [
                m
                for m in meetings
                if m.native_meeting_id and (needle in m.native_meeting_id or m.native_meeting_id in needle)
            ]
        if not matches:
            return None
        matches.sort(key=lambda m: m.updated_at or "", reverse=True)
        return matches[0]

    def plan_meeting(
        self,
        meeting_url: str,
        scheduled_at: str,
        title: str | None = None,
        leave_after_silence_minutes: float | None = None,
    ) -> Meeting:
        """POST /meetings with auto_join explicitly False -- registers a meeting ahead of time so
        list_scheduled_meetings() has a link + time to find and prompt about. recording_enabled/
        transcribe_enabled are set explicitly here too (belt-and-suspenders, in case anything ever
        reads them off the plan record), but they are NOT what governs the real dispatch call --
        dispatch_bot() sets them again, explicitly, on the actual POST /bots call that matters."""
        payload = {
            "meeting_url": meeting_url,
            "scheduled_at": scheduled_at,
            "auto_join": False,
            "recording_enabled": True,
            "transcribe_enabled": False,
        }
        if title:
            payload["title"] = title
        if leave_after_silence_minutes:
            payload["automatic_leave"] = {
                "max_time_left_alone": int(float(leave_after_silence_minutes) * 60 * 1000)
            }
        return Meeting.from_api(self._request("POST", "/meetings", json=payload).json())

    def delete_meeting(self, meeting_id) -> None:
        """Cancel a planned meeting -- only works while status is still "scheduled"/"idle" (Vexa
        409s once the bot lifecycle owns the record), which is exactly the safety property the
        stale-meeting cleanup and the planner UI's "delete" button both rely on."""
        self._request("DELETE", f"/meetings/{meeting_id}")

    # -- bots -------------------------------------------------------------------------

    def dispatch_bot(self, meeting_url: str) -> BotDispatchResult:
        """Send the bot into a meeting right now, record-only. `meeting_url` alone is enough --
        Vexa parses platform/native_meeting_id/passcode from the URL server-side on POST /bots
        itself; this is the one dispatch shape confirmed reliable throughout this project's
        testing (a two-step POST /meetings-then-native_meeting_id approach was found to silently
        drop the passcode)."""
        payload = {
            "meeting_url": meeting_url,
            "bot_name": self.bot_name,
            "transcribe_enabled": False,
            "recording_enabled": True,
        }
        return BotDispatchResult.from_api(self._request("POST", "/bots", json=payload).json())

    def dispatch_bot_by_native_id(self, platform: str, native_meeting_id: str) -> BotDispatchResult:
        """Same as dispatch_bot(), but by platform + native id instead of a URL -- skips Vexa's
        own URL parsing entirely (no passcode extraction), so this is a fallback for when only a
        bare id is known, not the recommended path. See send_bot CLI's warning to that effect."""
        payload = {
            "platform": platform,
            "native_meeting_id": native_meeting_id,
            "bot_name": self.bot_name,
            "transcribe_enabled": False,
            "recording_enabled": True,
        }
        return BotDispatchResult.from_api(self._request("POST", "/bots", json=payload).json())

    def stop_bot(self, platform: str, native_meeting_id: str) -> None:
        """DELETE /bots/{platform}/{native_meeting_id} -- force-releases a bot regardless of what
        state it's stuck in (a lobby wait that will never resolve, a hung join, etc.)."""
        self._request("DELETE", f"/bots/{platform}/{native_meeting_id}")

    # -- recordings ---------------------------------------------------------------------

    def list_recordings(self) -> list[Recording]:
        data = self._get_json("/recordings")
        rows = data.get("recordings", data if isinstance(data, list) else [])
        return [Recording.from_api(row) for row in rows]

    def get_recording_master(self, recording_id, media_type: str = "audio") -> dict:
        """GET /recordings/{id}/master?type=audio -- metadata including raw_url, the actual
        location of the media file (absolute, or a path relative to this API's own base url)."""
        return self._get_json(f"/recordings/{recording_id}/master", params={"type": media_type})

    def download_recording_media(self, raw_url: str) -> requests.Response:
        """Follow a recording's raw_url (from get_recording_master) and return the streamed
        response -- callers decide how to persist it (see RecordingDownloader)."""
        full_url = raw_url if raw_url.startswith(("http://", "https://")) else f"{self._base_url}{raw_url}"
        try:
            response = self._session.get(full_url, timeout=120, stream=True)
            response.raise_for_status()
        except requests.HTTPError as exc:
            raise VexaAPIError(f"GET {raw_url} failed: {exc}", status_code=exc.response.status_code) from exc
        except requests.RequestException as exc:
            raise VexaAPIError(f"GET {raw_url} failed: {exc}") from exc
        return response

    def check_outcome(self, meeting_id) -> MeetingOutcome:
        """For a meeting this workflow dispatched: has it reached a terminal state, and if so, did
        it actually produce a saved recording? Checked separately on purpose -- a meeting can
        reach status == "completed" while its recording never finishes uploading, so "meeting
        completed" alone isn't proof the recording is safe."""
        meeting = self.get_meeting(meeting_id)
        if meeting.status not in _TERMINAL_STATUSES:
            return MeetingOutcome(terminal=False)

        started_at, ended_at = meeting.recording_timing()

        if meeting.status == "failed":
            reason = meeting.completion_reason or meeting.failure_stage or "failed"
            return MeetingOutcome(
                terminal=True, success=False, reason=str(reason), started_at=started_at, ended_at=ended_at
            )

        matching = [r for r in self.list_recordings() if r.meeting_id == str(meeting_id)]
        completed = [r for r in matching if r.status == "completed"]
        if completed:
            return MeetingOutcome(
                terminal=True,
                success=True,
                recording_id=completed[0].id,
                started_at=started_at,
                ended_at=ended_at,
            )
        reason = f"meeting completed ({meeting.completion_reason}) but no completed recording found"
        return MeetingOutcome(terminal=True, success=False, reason=reason, started_at=started_at, ended_at=ended_at)

    # -- webhooks (optional instant-outcome receiver) --------------------------------------

    def set_webhook(self, url: str, secret: str, events: dict[str, bool]) -> None:
        """PUT /user/webhook. events is a dict like {"meeting.completed": True}, NOT a list --
        Vexa's API rejects a list with a 422 ("Input should be a valid dictionary")."""
        payload = {"webhook_url": url, "webhook_secret": secret, "webhook_events": events}
        self._request("PUT", "/user/webhook", json=payload)

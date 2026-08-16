"""
Typed models for the shapes VexaClient hands back, instead of every caller re-deriving the same
fields (native_meeting_id vs. data.native_meeting_id, etc.) out of a raw dict by hand. Each
model keeps the original API response around as `.raw` for anything not modeled explicitly --
Vexa's OpenAPI schema types several of these fields as an open dict, and this project has
repeatedly needed a field nobody thought to add a property for.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Vexa's own fixed platform enum (see the Meetings API docs' "Platforms" table) -- used only to
# make an untitled-meeting fallback read naturally ("Teams meeting `...`" instead of "teams
# meeting `...`"); an unrecognized value still degrades gracefully via .title().
PLATFORM_LABELS = {
    "teams": "Teams",
    "google_meet": "Google Meet",
    "zoom": "Zoom",
    "jitsi": "Jitsi",
}


@dataclass
class Meeting:
    """One row from GET /meetings or GET /meetings/{id}. Some fields (title, native_meeting_id,
    platform, scheduled_at) have been observed at the top level on some endpoints/versions and
    nested under "data" on others -- from_api() checks both so callers never have to."""

    id: str
    status: str | None
    native_meeting_id: str | None = None
    platform: str | None = None
    title: str | None = None
    scheduled_at: str | None = None
    constructed_meeting_url: str | None = None
    updated_at: str | None = None
    completion_reason: str | None = None
    failure_stage: str | None = None
    raw: dict = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_api(cls, payload: dict) -> "Meeting":
        inner = payload.get("data") or {}
        return cls(
            id=str(payload.get("id")),
            status=payload.get("status"),
            native_meeting_id=payload.get("native_meeting_id") or inner.get("native_meeting_id"),
            platform=payload.get("platform") or inner.get("platform"),
            title=payload.get("title") or inner.get("title"),
            scheduled_at=payload.get("scheduled_at") or payload.get("start_time") or inner.get("scheduled_at"),
            constructed_meeting_url=payload.get("constructed_meeting_url"),
            updated_at=payload.get("updated_at"),
            completion_reason=payload.get("completion_reason"),
            failure_stage=payload.get("failure_stage"),
            raw=payload,
        )

    @property
    def status_transitions(self) -> list[dict]:
        return (self.raw.get("data") or {}).get("status_transition") or []

    def display_title(self) -> str:
        """A meeting planned without a title falls back to "{Platform} meeting `{native_id}`"
        rather than a generic, indistinguishable "(untitled meeting)" -- the platform's own
        native id is the one durable identifier Vexa's API always exposes. Only falls back to
        the fully generic string if there's no native id either (a malformed/incomplete record)."""
        if self.title:
            return self.title
        if not self.native_meeting_id:
            return "(untitled meeting)"
        label = PLATFORM_LABELS.get(self.platform or "") or ((self.platform or "").title() or None)
        prefix = f"{label} meeting" if label else "Meeting"
        return f"{prefix} `{self.native_meeting_id}`"

    def time_entered_status(self, status: str) -> str | None:
        """Timestamp of the most recent transition INTO `status`, or None if it never happened.
        Used to time how long a meeting has been stuck in a given non-terminal status (e.g.
        "stopping") independent of when it was originally dispatched."""
        for t in reversed(self.status_transitions):
            if t.get("to") == status:
                return t.get("timestamp")
        return None

    def recording_timing(self) -> tuple[str | None, str | None]:
        """Best-effort (started_at, ended_at) for a terminal meeting, sourced from
        data.status_transition -- Vexa doesn't document a dedicated "recording started/ended"
        field on the meeting record itself. started_at is the timestamp of the transition INTO
        "active" (the bot was actually admitted and started recording, not just dispatched) --
        None if the bot never got that far. ended_at is the transition into whatever terminal
        status was reached, falling back to the last transition's timestamp, then updated_at."""
        transitions = self.status_transitions
        started_at = next((t.get("timestamp") for t in transitions if t.get("to") == "active"), None)
        ended_at = next(
            (t.get("timestamp") for t in transitions if t.get("to") in ("completed", "failed")), None
        )
        if not ended_at and transitions:
            ended_at = transitions[-1].get("timestamp")
        if not ended_at:
            ended_at = self.updated_at
        return started_at, ended_at


@dataclass
class Recording:
    """One row from GET /recordings."""

    id: str | None
    status: str | None
    meeting_id: str | None
    raw: dict = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_api(cls, payload: dict) -> "Recording":
        return cls(
            id=str(payload.get("id") or payload.get("recording_id")) if (payload.get("id") or payload.get("recording_id")) is not None else None,
            status=payload.get("status"),
            meeting_id=str(payload.get("meeting_id")) if payload.get("meeting_id") is not None else None,
            raw=payload,
        )


@dataclass
class BotDispatchResult:
    """The response from POST /bots."""

    meeting_id: str | None
    native_meeting_id: str | None
    platform: str | None
    raw: dict = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_api(cls, payload: dict) -> "BotDispatchResult":
        meeting_id = payload.get("id")
        if meeting_id is None:
            meeting_id = payload.get("meeting_id")
        return cls(
            meeting_id=str(meeting_id) if meeting_id is not None else None,
            native_meeting_id=payload.get("native_meeting_id"),
            platform=payload.get("platform"),
            raw=payload,
        )


@dataclass
class MeetingOutcome:
    """Whether a dispatched meeting has reached a terminal state, and if so, whether it actually
    produced a saved recording -- see VexaClient.check_outcome()."""

    terminal: bool
    success: bool | None = None
    reason: str | None = None
    recording_id: str | None = None
    started_at: str | None = None
    ended_at: str | None = None


@dataclass
class TranscriptSegment:
    """One entry from GET /transcripts/{platform}/{native_meeting_id} -- a diarized, word-timed
    slice of the meeting. `completed=False` marks a live draft still being revised; this project
    only ever fetches after a meeting is terminal, so every segment it sees is confirmed."""

    text: str
    speaker: str | None = None
    start: float | None = None
    end: float | None = None
    language: str | None = None
    completed: bool | None = None
    confidence: float | None = None
    raw: dict = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_api(cls, payload: dict) -> "TranscriptSegment":
        return cls(
            text=payload.get("text") or "",
            speaker=payload.get("speaker"),
            start=payload.get("start"),
            end=payload.get("end"),
            language=payload.get("language"),
            completed=payload.get("completed"),
            confidence=payload.get("confidence"),
            raw=payload,
        )


@dataclass
class Transcript:
    """GET /transcripts/{platform}/{native_meeting_id} response -- a meeting's full diarized
    transcript. `raw` keeps the original response so TranscriptDownloader can persist full
    fidelity (word-level timestamps, confidence, etc.) alongside the flattened .txt it also
    writes."""

    segments: list[TranscriptSegment] = field(default_factory=list)
    raw: dict = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_api(cls, payload: dict) -> "Transcript":
        rows = payload.get("segments") or []
        return cls(segments=[TranscriptSegment.from_api(row) for row in rows], raw=payload)

    def word_count(self) -> int:
        return sum(len(s.text.split()) for s in self.segments)

    def speakers(self) -> list[str]:
        """Unique speaker names, in first-appearance order."""
        seen: list[str] = []
        for s in self.segments:
            if s.speaker and s.speaker not in seen:
                seen.append(s.speaker)
        return seen

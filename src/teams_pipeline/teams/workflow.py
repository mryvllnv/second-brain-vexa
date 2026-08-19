"""
TeamsMeetingWorkflow -- post-meeting pipeline for the "manual Record" capture model: no bot is
dispatched into the meeting anymore; this workflow's only job is to notice, on a timer, that a
Teams meeting has ended, pull its transcript (preferred) or recording (fallback) from Microsoft
Graph, run it through the Hermes-derived summarizer, and post the result into the configured
Teams channel.

Why Vexa dispatch was removed: capture is now the organizer manually clicking Record (and,
ideally, "Start transcription") in the Teams meeting UI -- there's no bot to send, no "yes/no"
prompt, no dispatch/stop/stuck-admission machinery, none of the VexaClient/WatchStateStore
plumbing the earlier version of this file had. What replaces "wait for Vexa to confirm the
recording" is simpler and slower: poll the organizer's calendar (Calendars.Read) for events that
have ended, resolve each one's onlineMeeting object (OnlineMeetings.Read.All), and check whether
Graph now has a recording for it (OnlineMeetingRecording.Read.All) -- see hermes/graph_meetings.py's
module docstring for the full permission list and why each one is needed. Teams' own native
transcription is deliberately not used (no OnlineMeetingTranscript.Read.All, no transcript lookup
at all) -- transcription always runs through this project's own ASR against the recording
(hermes/pipeline.py's transcribe_fn). Teams can take a few minutes after a meeting ends to finish
processing the recording, so a meeting may come back "nothing yet" for a few poll ticks before
it's ready -- this workflow just leaves it unmarked and tries again next tick, rather than treating
that as a failure.

Message posting (teams/graph_client.py's TeamsGraphClient) is unrelated to any of this and
unchanged -- it's the plain Graph channel-message API, still needed regardless of how capture
happens, since there's still no Bot Framework endpoint to push through.

The actual "meeting -> summary" logic lives in the sibling `hermes/` package (graph_meetings.py
for resolving the meeting/recording, pipeline.py for ffmpeg+ASR+summarize, store.py for the
dedupe ledger) -- this module is the only place that imports both `teams/` and `hermes/` and ties
them together.

Run the poller:

    python -m teams_pipeline.teams.bot
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from ..core.settings import Settings
from ..hermes.graph_meetings import GraphMeetingsClient, GraphMeetingsError
from ..hermes.pipeline import HermesPostMeetingPipeline, HermesSummaryPayload
from ..hermes.store import ProcessedMeetingsStore
from .cards import TeamsCardFormatter as Cards
from .graph_client import TeamsGraphClient, TeamsGraphError


class TeamsMeetingWorkflow:
    def __init__(
        self,
        settings: Settings,
        graph: TeamsGraphClient,
        meetings: GraphMeetingsClient,
        processed: ProcessedMeetingsStore,
        hermes_pipeline: HermesPostMeetingPipeline | None = None,
    ):
        self.settings = settings
        self.graph = graph
        self.meetings = meetings
        self.processed = processed
        # transcribe_fn/summarize_fn aren't configured yet (see hermes_pipeline.py's stubs) -- the
        # default here still lets this run end-to-end, it just posts an honest "couldn't generate
        # a summary" message to Teams until real ones are plugged in.
        self.hermes = hermes_pipeline or HermesPostMeetingPipeline()

    async def post(self, html: str) -> str | None:
        """Public -- kept for parity with the previous version's interface (nothing outside this
        module currently calls it, since there's no command bot posting ad hoc replies anymore)."""
        return await self._post(html)

    async def _post(self, html: str) -> str | None:
        try:
            return await asyncio.to_thread(self.graph.post_message, html)
        except TeamsGraphError as exc:
            print(f"[teams_workflow] could not post message: {exc}")
            return None

    # -- finding meetings that have ended ----------------------------------------------------

    def _finished_events(self) -> list[dict]:
        now = datetime.now(timezone.utc)
        start = now - timedelta(hours=self.settings.teams_meeting_lookback_hours)
        try:
            events = self.meetings.list_calendar_events(start.isoformat(), now.isoformat())
        except GraphMeetingsError as exc:
            print(f"[teams_workflow] could not list calendar events: {exc}")
            return []

        finished = []
        for event in events:
            end = (event.get("end") or {}).get("dateTime")
            if not end:
                continue
            try:
                end_dt = datetime.fromisoformat(end).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if end_dt > now:
                continue  # still in progress
            join_url = (event.get("onlineMeeting") or {}).get("joinUrl")
            if not join_url:
                continue  # not a Teams meeting
            finished.append(event)
        return finished

    # -- processing one meeting -----------------------------------------------------------------

    def _process_one_event(self, event: dict) -> HermesSummaryPayload | None:
        """Synchronous -- run inside asyncio.to_thread() by the caller, same as the ffmpeg/ASR
        work it may end up doing. Returns None (and does NOT mark the event processed) when
        Graph doesn't have anything usable yet -- the caller retries this event next tick."""
        event_id = event["id"]
        title = event.get("subject") or "(untitled meeting)"
        join_url = event["onlineMeeting"]["joinUrl"]

        online_meeting = self.meetings.find_online_meeting(join_url)
        if online_meeting is None:
            print(f"[teams_workflow] {event_id} ({title!r}): no onlineMeeting resolved yet, will retry")
            return None

        online_meeting_id = online_meeting["id"]
        recordings = self.meetings.list_recordings(online_meeting_id)
        if not recordings:
            print(f"[teams_workflow] {event_id} ({title!r}): no recording yet, will retry")
            return None
        content_iter = self.meetings.iter_recording_content(online_meeting_id, recordings[-1]["id"])
        payload = self.hermes.run(
            meeting_id=online_meeting_id, native_id=event_id, title=title, content_iter=content_iter,
        )

        self.processed.mark_processed(event_id)
        return payload

    async def check_finished_meetings_once(self) -> None:
        for event in self._finished_events():
            event_id = event["id"]
            if self.processed.is_processed(event_id):
                continue
            title = event.get("subject") or "(untitled meeting)"
            id_display = f"<code>{event_id}</code>"
            try:
                payload = await asyncio.to_thread(self._process_one_event, event)
            except Exception as exc:  # noqa: BLE001 -- one bad meeting must not break the poll
                print(f"[teams_workflow] processing failed for {event_id} ({title!r}): {exc!r}")
                await self._post(Cards.summary_failed_message(title=title, id_display=id_display, error=str(exc)))
                self.processed.mark_processed(event_id)  # a hard failure isn't going to fix itself on retry
                continue
            if payload is None:
                continue  # Graph doesn't have a transcript/recording ready yet -- try again next tick
            print(f"[teams_workflow] summary ready for {event_id}")
            html = Cards.summary_message(
                title=title, id_display=id_display, summary_text=payload.summary, action_items=payload.action_items
            )
            await self._post(html)

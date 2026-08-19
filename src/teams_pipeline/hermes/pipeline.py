"""
HermesPostMeetingPipeline -- turns a Teams meeting's recording (see hermes/graph_meetings.py) into
a summary. Called from teams/workflow.py's check_finished_meetings_once() once a finished
meeting's onlineMeeting record is resolved.

Why this doesn't talk to Vexa at all: capture is the organizer manually clicking Record in the
Teams meeting UI -- there's no bot, no dispatch, no recording_id to ask a bot for. Everything this
pipeline needs comes from Microsoft Graph (hermes/graph_meetings.py's GraphMeetingsClient), which
is why it takes raw byte chunks as input instead of a client + id.

Teams' own native transcription is deliberately NOT used, even though Graph could supply it (via
OnlineMeetingTranscript.Read.All if the organizer also started transcription) -- transcription
always runs through this project's own ASR instead, so run() always takes the ffmpeg + transcribe_fn
path: fetch recording bytes -> ffmpeg-extract audio -> transcribe_fn -> summarize_fn ->
HermesSummaryPayload. Same ephemeral-tempdir behavior this module always had: nothing is written
outside a `with tempfile.TemporaryDirectory()` block, and it's gone the moment run() returns --
only the transcript TEXT (a plain string) and the resulting HermesSummaryPayload survive.

HermesSummaryPayload is a deliberately DUPLICATED, not imported, mirror of
plugins.teams_pipeline.models.TeamsMeetingSummaryPayload from the vendored Hermes code in the
sibling meeting-transcript-pipeline project -- that's a separate repo/project, not a dependency of
this one. Field names line up on purpose, so a real transcribe_fn/summarize_fn built for that
project can be dropped in here unchanged.

transcribe_fn/summarize_fn are injection points, same pattern as TeamsMeetingPipeline's
constructor in the vendored code. The default stubs raise loudly instead of fabricating a
transcript/summary -- workflow.py's caller catches that and posts an honest "couldn't generate a
summary" message to Teams rather than silently producing nothing.
"""

from __future__ import annotations

import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

# Re-encode to mono 16kHz WAV -- the shape most local/self-hosted ASR models expect, regardless of
# what Teams' own recording container actually is.
_FFMPEG_AUDIO_ARGS = ["-vn", "-ac", "1", "-ar", "16000", "-f", "wav"]


@dataclass
class HermesSummaryPayload:
    """Mirrors plugins.teams_pipeline.models.TeamsMeetingSummaryPayload's field names -- see
    module docstring for why this is a duplicate, not an import."""

    meeting_id: str
    native_id: str | None
    title: str
    transcript_text: str
    summary: str
    action_items: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    key_decisions: list[str] = field(default_factory=list)


TranscribeFn = Callable[[Path], str]
SummarizeFn = Callable[..., HermesSummaryPayload]


def _default_transcribe_fn(audio_path: Path) -> str:
    raise NotImplementedError(
        "no transcribe_fn configured -- HermesPostMeetingPipeline needs a real ASR function "
        "plugged in (construct it with transcribe_fn=your_fn). Left unimplemented on purpose, "
        "same as meeting-transcript-pipeline/tools/transcription_tools.py's stub on the sibling "
        "project -- this project has no ASR model chosen yet."
    )


def _default_summarize_fn(
    *, meeting_id: str, native_id: str | None, title: str, transcript_text: str
) -> HermesSummaryPayload:
    raise NotImplementedError(
        "no summarize_fn configured -- HermesPostMeetingPipeline needs a real summarizer/LLM call "
        "plugged in (construct it with summarize_fn=your_fn)."
    )


class HermesPostMeetingPipeline:
    """raw recording bytes -> ffmpeg -> transcribe_fn -> summarize_fn -> HermesSummaryPayload.
    Synchronous by design -- callers (TeamsMeetingWorkflow) run this inside asyncio.to_thread(),
    the same pattern already used for graph.post_message/update_message."""

    def __init__(
        self,
        *,
        transcribe_fn: TranscribeFn = _default_transcribe_fn,
        summarize_fn: SummarizeFn = _default_summarize_fn,
        ffmpeg_path: str = "ffmpeg",
    ):
        self.transcribe_fn = transcribe_fn
        self.summarize_fn = summarize_fn
        self.ffmpeg_path = ffmpeg_path

    def _extract_audio(self, source_path: Path, workdir: Path) -> Path:
        out_path = workdir / "audio.wav"
        cmd = [self.ffmpeg_path, "-y", "-i", str(source_path), *_FFMPEG_AUDIO_ARGS, str(out_path)]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"ffmpeg failed (exit {result.returncode}): {result.stderr[-2000:]}")
        return out_path

    def run(
        self, *, meeting_id: str, native_id: str | None, title: str, content_iter: Iterable[bytes]
    ) -> HermesSummaryPayload:
        """ffmpeg-extract audio from the raw recording and run your own ASR on it -- always, even
        if Teams' own transcription was available, since that's deliberately not used here."""
        with tempfile.TemporaryDirectory(prefix="hermes-meeting-") as tmp:
            workdir = Path(tmp)
            # Extension doesn't matter -- ffmpeg sniffs the container -- and nothing here ever
            # needs to be found on disk by a person; this file is gone the moment this `with`
            # block exits.
            raw_path = workdir / "recording.raw"
            with open(raw_path, "wb") as f:
                for chunk in content_iter:
                    f.write(chunk)

            audio_path = self._extract_audio(raw_path, workdir)
            transcript_text = self.transcribe_fn(audio_path)
            # raw_path and audio_path are deleted here, on tempdir teardown -- only
            # transcript_text (a plain string, already in memory) survives past this point.

        return self.summarize_fn(
            meeting_id=meeting_id, native_id=native_id, title=title, transcript_text=transcript_text
        )

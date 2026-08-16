"""
PlannerUIServer -- minimal local web UI for planning Vexa meetings ahead of time -- registration
only, no auto-join.

Usage:

    python -m vexa_poc.web.planner_ui [port]

Then open http://localhost:8787 (or whatever port you passed), paste a meeting link, pick a
date/time in your local timezone, and submit. This calls VexaClient.plan_meeting() under the
hood -- the same thing the plan-meeting CLI does -- with auto_join explicitly false.

Dispatch is deliberately NOT done here and NOT left to Vexa's own auto-join sweep -- see
VexaClient's module docstring for the debugging history behind that decision. This UI's job is
just to register the meeting (link + time) so MeetingWorkflow's poller has something to find and
prompt about. The meeting queue below also reads WatchStateStore (read-only, the same file
MeetingWorkflow/SlackMeetingBot share) to show whether Slack has already prompted for / is
currently watching each meeting -- this UI never writes to that file.
"""

from __future__ import annotations

import html
import json
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from ..vexa.api_client import VexaClient
from ..core.exceptions import VexaAPIError
from ..core.models import Meeting, Recording
from ..vexa.recordings import RecordingDownloader
from ..core.settings import Settings
from ..vexa.transcripts import TranscriptDownloader
from ..core.watch_state import WatchStateStore

PAGE_TEMPLATE = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Vexa Meeting Planner</title>
<style>
  body {{ font-family: -apple-system, system-ui, sans-serif; max-width: 720px; margin: 40px auto; padding: 0 16px; color: #222; }}
  h1 {{ font-size: 20px; margin-top: 32px; }}
  h1:first-of-type {{ margin-top: 0; }}
  label {{ display: block; margin-top: 16px; font-weight: 600; font-size: 14px; }}
  input[type=text], input[type=datetime-local] {{ width: 100%; padding: 8px; font-size: 14px; box-sizing: border-box; margin-top: 4px; }}
  button {{ margin-top: 20px; padding: 10px 18px; font-size: 14px; cursor: pointer; }}
  .msg {{ margin-top: 16px; padding: 12px; border-radius: 4px; white-space: pre-wrap; font-family: monospace; font-size: 12px; }}
  .ok {{ background: #e6f7e6; border: 1px solid #9c9; }}
  .err {{ background: #fbe6e6; border: 1px solid #c99; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 12px; font-size: 13px; }}
  th, td {{ text-align: left; padding: 6px 8px; border-bottom: 1px solid #ddd; }}
  .hint {{ color: #666; font-size: 12px; margin-top: 4px; }}
  .meeting-row {{ margin-top: 8px; padding: 8px 10px; border: 1px solid #ddd; border-radius: 4px; }}
  .meeting-row summary {{ cursor: pointer; font-size: 14px; }}
  .meeting-row summary .hint {{ display: block; margin-top: 2px; }}
  .log {{ background: #f7f7f7; border-radius: 4px; padding: 10px; margin-top: 8px; font-size: 12px; white-space: pre-wrap; }}
  .badge {{ display: inline-block; padding: 1px 8px; border-radius: 10px; font-size: 11px; font-weight: 600; margin-left: 6px; }}
  .b-live {{ background: #fff4cc; color: #8a6d00; }}
  .b-ok {{ background: #e6f7e6; color: #2a7a2a; }}
  .b-err {{ background: #fbe6e6; color: #a33; }}
  .b-wait {{ background: #e6eefb; color: #2a5a9a; }}
  .b-declined {{ background: #eee; color: #666; }}
  .delete-form {{ margin-top: 8px; display: inline-block; margin-right: 8px; }}
  .delete-btn {{ background: #fbe6e6; border: 1px solid #e0a0a0; color: #a33; padding: 4px 10px; font-size: 12px; border-radius: 4px; cursor: pointer; }}
  .delete-btn:hover {{ background: #f7d3d3; }}
  .stop-btn {{ background: #fff4cc; border: 1px solid #e0c060; color: #8a6d00; padding: 4px 10px; font-size: 12px; border-radius: 4px; cursor: pointer; }}
  .stop-btn:hover {{ background: #ffe9a3; }}
  .panel-header {{ display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; }}
  .panel-header h1 {{ margin: 32px 0 0 0; }}
  .cleanup-form {{ margin-left: auto; margin-top: 0; }}
  .freshness {{ font-size: 12px; color: #888; }}
  .freshness.freshness-err {{ color: #a33; }}
  #filter-input {{ margin-top: 8px; }}
  .filter-hidden {{ display: none !important; }}
</style>
</head>
<body>
<h1>Plan a meeting</h1>
<p class="hint">Planning only — no auto-join. This just registers the meeting with Vexa;
the Slack workflow decides when to actually send the bot.</p>
<form method="POST" action="/plan">
  <label>Meeting link</label>
  <input type="text" name="meeting_url" placeholder="https://teams.microsoft.com/meet/..." required>

  <label>Date &amp; time (your local time)</label>
  <input type="datetime-local" name="scheduled_at" required>

  <label>Title (optional)</label>
  <input type="text" name="title" placeholder="Standup">

  <label>Leave after N minutes of silence (optional)</label>
  <input type="text" name="silence_minutes" placeholder="10 (default) — try 1 for faster testing">

  <button type="submit">Plan meeting</button>
</form>
{message}
<label for="filter-input">Filter (title or native id)</label>
<input type="text" id="filter-input" placeholder="Type to filter the queue and recordings below...">
<div class="panel-header">
  <h1>Meeting queue &amp; logs</h1><span id="queue-freshness" class="freshness"></span>
  <form method="POST" action="/cleanup" class="cleanup-form"
    onsubmit="return confirm('Cancel every planned meeting still in the queue, delete ALL local recording and transcript files, and prune dead watch-state entries? This cannot be undone.');">
    <button type="submit" class="delete-btn">Clean up everything</button>
  </form>
</div>
<p class="hint">Auto-refreshes every 10s (the form above is left alone). Click a meeting to see its join/leave activity log.</p>
<div id="queue-panel">{queue}</div>
<div class="panel-header"><h1>Recent recordings</h1><span id="recordings-freshness" class="freshness"></span></div>
<div id="recordings-panel">{recordings}</div>
<script>
var lastUpdated = {{ queue: Date.now(), recordings: Date.now() }};
var fetchFailed = {{ queue: false, recordings: false }};

function refreshPanel(id, url, key) {{
  fetch(url).then(function (r) {{
    if (!r.ok) throw new Error('bad status ' + r.status);
    return r.text();
  }}).then(function (txt) {{
    document.getElementById(id).innerHTML = txt;
    lastUpdated[key] = Date.now();
    fetchFailed[key] = false;
    applyFilter();
  }}).catch(function () {{
    fetchFailed[key] = true;
  }});
}}

function applyFilter() {{
  var q = (document.getElementById('filter-input').value || '').trim().toLowerCase();
  document.querySelectorAll('#queue-panel .meeting-row').forEach(function (row) {{
    row.classList.toggle('filter-hidden', q !== '' && row.textContent.toLowerCase().indexOf(q) === -1);
  }});
  document.querySelectorAll('#recordings-panel tr').forEach(function (row, idx) {{
    if (idx === 0) return;
    row.classList.toggle('filter-hidden', q !== '' && row.textContent.toLowerCase().indexOf(q) === -1);
  }});
}}

function updateFreshnessLabels() {{
  ['queue', 'recordings'].forEach(function (key) {{
    var el = document.getElementById(key + '-freshness');
    if (!el) return;
    if (fetchFailed[key]) {{
      el.textContent = 'update failed, retrying...';
      el.className = 'freshness freshness-err';
      return;
    }}
    var secs = Math.round((Date.now() - lastUpdated[key]) / 1000);
    el.textContent = secs < 2 ? 'updated just now' : ('updated ' + secs + 's ago');
    el.className = 'freshness';
  }});
}}

document.getElementById('filter-input').addEventListener('input', applyFilter);
setInterval(function () {{
  refreshPanel('queue-panel', '/fragment/queue', 'queue');
  refreshPanel('recordings-panel', '/fragment/recordings', 'recordings');
}}, 10000);
setInterval(updateFreshnessLabels, 1000);
updateFreshnessLabels();
</script>
</body>
</html>
"""

STATUS_LABELS = {
    "idle": ("Not scheduled yet", "b-wait"),
    "scheduled": ("Waiting for start time", "b-wait"),
    "requested": ("Dispatch requested — bot starting up", "b-live"),
    "joining": ("Bot joining the meeting", "b-live"),
    "awaiting_admission": ("Bot is in the lobby, waiting to be admitted", "b-live"),
    "needs_help": ("Bot needs help — check manually", "b-err"),
    "active": ("Bot is in the meeting, recording", "b-live"),
    "stopping": ("Bot is leaving the meeting", "b-live"),
    "completed": ("Finished — recording ready", "b-ok"),
    "failed": ("Failed", "b-err"),
}
QUEUE_STATUSES_TO_SHOW = set(STATUS_LABELS.keys())

# Statuses meaning "a bot is actually dispatched and running (or trying to)" -- the set the "Stop
# bot" button offers itself for.
LIVE_STOPPABLE_STATUSES = {"requested", "joining", "awaiting_admission", "needs_help", "active", "stopping"}


def _friendly_status(meeting: Meeting) -> tuple[str, str]:
    label, css = STATUS_LABELS.get(meeting.status or "", (meeting.status or "unknown", "b-wait"))
    if meeting.status == "completed" and meeting.completion_reason:
        label = f"Finished — recording ready ({meeting.completion_reason})"
    elif meeting.status == "failed":
        bits = [b for b in (meeting.failure_stage, meeting.completion_reason) if b]
        if bits:
            label = f"Failed at {' / '.join(bits)}"
    return label, css


def _format_transition(t: dict) -> str:
    ts = t.get("timestamp") or ""
    ts_short = ts.replace("T", " ").split(".")[0] if ts else "?"
    frm = t.get("from") or "start"
    to = t.get("to", "?")
    line = f"{ts_short} UTC   {frm} -> {to}"
    reason = t.get("reason")
    if reason:
        line += f"\n              {reason}"
    return line


class PlannerUIServer:
    def __init__(
        self,
        settings: Settings,
        client: VexaClient,
        watch_state: WatchStateStore,
        downloader: RecordingDownloader,
        transcript_downloader: TranscriptDownloader,
    ):
        self.settings = settings
        self.client = client
        self.watch_state = watch_state
        self.downloader = downloader
        self.transcript_downloader = transcript_downloader

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> "PlannerUIServer":
        settings = settings or Settings.load()
        client = VexaClient.from_settings(settings)
        return cls(
            settings,
            client,
            WatchStateStore(settings.watch_state_path),
            RecordingDownloader(client, settings.recording_dir),
            TranscriptDownloader(client, settings.transcript_dir),
        )

    # -- rendering ------------------------------------------------------------------------

    def render_meeting_queue(self) -> str:
        try:
            meetings = self.client.list_meetings()
        except VexaAPIError as exc:
            return f'<p class="hint">Could not load meetings: {html.escape(str(exc))}</p>'

        cleared = self.watch_state.cleared_meeting_ids()
        rows = [m for m in meetings if m.status in QUEUE_STATUSES_TO_SHOW and str(m.id) not in cleared]
        if not rows:
            return '<p class="hint">(no meetings yet — plan one above)</p>'
        rows.sort(key=lambda m: m.updated_at or "", reverse=True)
        rows = rows[:15]

        watch_state = self.watch_state.read_all()
        parts = [self._render_meeting_row(m, watch_state) for m in rows]
        return "".join(parts)

    def _fetch_meeting_detail(self, meeting_id) -> Meeting | None:
        try:
            return self.client.get_meeting(meeting_id)
        except VexaAPIError:
            return None

    def _render_meeting_row(self, meeting: Meeting, watch_state: dict) -> str:
        title = meeting.display_title()
        label, css = _friendly_status(meeting)
        detail = self._fetch_meeting_detail(meeting.id)
        transitions = detail.status_transitions if detail else []
        last_error = ((detail.raw.get("data") or {}).get("last_error") or {}) if detail else {}

        log_lines = []
        row_data = meeting.raw.get("data") or {}
        auto_join_error = row_data.get("auto_join_error")
        if auto_join_error:
            log_lines.append(f"auto-join failing: {auto_join_error}")
            next_retry = row_data.get("auto_join_next_retry")
            if next_retry:
                log_lines.append(f"  (will keep retrying — next attempt ~{next_retry})")
        log_lines.extend(_format_transition(t) for t in transitions)
        if last_error.get("reason"):
            log_lines.append(f"error: {last_error['reason']}")
        if detail is None:
            log_lines.append("(could not load detail log)")
        log_text = "\n".join(log_lines) if log_lines else "(no activity logged yet)"

        meta_bits = [f"native id: {meeting.native_meeting_id}"] if meeting.native_meeting_id else []
        if meeting.scheduled_at:
            meta_bits.append(f"scheduled {meeting.scheduled_at} UTC")
        # transcribe_enabled lives under "data" on both the list row and the detail fetch --
        # prefer the detail fetch (GET /meetings/{id} always returns the full data block; the list
        # endpoint's row is documented as sometimes slimmer) but fall back to the list row so this
        # still shows up even if the detail fetch failed for this meeting.
        detail_data = (detail.raw.get("data") or {}) if detail else {}
        transcribe_enabled = detail_data.get("transcribe_enabled")
        if transcribe_enabled is None:
            transcribe_enabled = row_data.get("transcribe_enabled")
        if transcribe_enabled is not None:
            meta_bits.append(f"transcription: {'on' if transcribe_enabled else 'off'}")
        meta = " · ".join(meta_bits)

        slack_badge = self._slack_badge(meeting, watch_state)
        delete_form = self._delete_form(meeting)
        stop_form = self._stop_form(meeting)

        return (
            """<details class="meeting-row">
  <summary><strong>{title}</strong><span class="badge {css}">{label}</span>{slack_badge}
    <span class="hint">{meta}</span>
  </summary>
  <pre class="log">{log}</pre>
  {delete_form}{stop_form}
</details>"""
        ).format(
            title=html.escape(title), css=css, label=html.escape(label), slack_badge=slack_badge,
            meta=html.escape(meta), log=html.escape(log_text), delete_form=delete_form, stop_form=stop_form,
        )

    @staticmethod
    def _slack_badge(meeting: Meeting, watch_state: dict) -> str:
        # "prompted" is never cleared, but "watching" IS removed once the outcome graph reports --
        # so once a meeting is terminal and no longer in "watching", the outcome was already
        # reported, not still awaiting a Yes/No click.
        prompted_entry = watch_state.get("prompted", {}).get(str(meeting.id))
        watch_entry = watch_state.get("watching", {}).get(str(meeting.id))
        is_prompted = str(meeting.id) in watch_state.get("prompted", {})
        is_declined = bool(prompted_entry and prompted_entry.get("declined"))
        is_terminal = meeting.status in ("completed", "failed")
        if watch_entry:
            return '<span class="badge b-live">Slack: watching for outcome</span>'
        if is_prompted and is_terminal:
            return '<span class="badge b-ok">Slack: outcome reported</span>'
        if is_declined:
            return '<span class="badge b-declined">Slack: declined ("No")</span>'
        if is_prompted:
            return '<span class="badge b-wait">Slack: prompted, awaiting response</span>'
        return ""

    @staticmethod
    def _delete_form(meeting: Meeting) -> str:
        # Deletable only while still "scheduled"/"idle" -- Vexa 409s once the bot lifecycle owns
        # the record.
        if meeting.status not in ("scheduled", "idle") or meeting.id is None:
            return ""
        return (
            '<form method="POST" action="/delete_meeting" class="delete-form" '
            "onsubmit=\"return confirm('Delete this planned meeting? This cannot be undone.');\">"
            '<input type="hidden" name="meeting_id" value="{mid}">'
            '<button type="submit" class="delete-btn">Delete meeting</button>'
            "</form>"
        ).format(mid=html.escape(str(meeting.id)))

    @staticmethod
    def _stop_form(meeting: Meeting) -> str:
        if meeting.status not in LIVE_STOPPABLE_STATUSES or not meeting.platform or not meeting.native_meeting_id:
            return ""
        return (
            '<form method="POST" action="/stop_bot" class="delete-form" '
            "onsubmit=\"return confirm('Stop this bot? It will leave the meeting immediately.');\">"
            '<input type="hidden" name="platform" value="{platform}">'
            '<input type="hidden" name="native_id" value="{native_id}">'
            '<button type="submit" class="stop-btn">Stop bot</button>'
            "</form>"
        ).format(platform=html.escape(meeting.platform), native_id=html.escape(meeting.native_meeting_id))

    def _meeting_ref_map(self) -> dict[str, tuple[str, str | None]]:
        """internal meeting record id (str) -> (native_meeting_id, platform) -- /recordings only
        exposes the internal id, so the recordings/transcripts table has to join against /meetings
        both to show a human-recognizable id AND, for transcripts, to get the platform
        GET /transcripts/{platform}/{native_id} needs (transcripts have no numeric-id route)."""
        try:
            meetings = self.client.list_meetings()
        except VexaAPIError:
            return {}
        return {m.id: (m.native_meeting_id, m.platform) for m in meetings if m.id and m.native_meeting_id}

    @staticmethod
    def _pick_recording_for_meeting(meeting_id: str, rows: list[Recording]) -> Recording | None:
        matches = [r for r in rows if r.meeting_id == str(meeting_id)]
        if not matches:
            return None
        completed = [r for r in matches if r.status == "completed"]
        return (completed or matches)[0]

    def render_recordings(self) -> str:
        try:
            rows = self.client.list_recordings()
        except VexaAPIError as exc:
            return f'<p class="hint">Could not load recordings: {html.escape(str(exc))}</p>'
        if not rows:
            return '<p class="hint">(none yet)</p>'

        meeting_refs = self._meeting_ref_map()
        cleared = self.watch_state.cleared_meeting_ids()
        meeting_ids = {r.meeting_id for r in rows if r.meeting_id is not None and str(r.meeting_id) not in cleared}

        def sort_key(m):
            try:
                return int(m)
            except (TypeError, ValueError):
                return 0

        meeting_ids = sorted(meeting_ids, key=sort_key, reverse=True)[:20]

        parts = ["<table><tr><th>Meeting ID</th><th>Status</th><th>Recording</th><th>Transcript</th></tr>"]
        for meeting_id in meeting_ids:
            rec = self._pick_recording_for_meeting(meeting_id, rows)
            status = rec.status if rec else "unknown"
            rid = rec.id if rec else None
            native_id, platform = meeting_refs.get(str(meeting_id), (str(meeting_id), None))

            if status == "completed" and rid is not None:
                cached = self.downloader.local_path(rid) is not None
                link_text = "Download (saved)" if cached else "Download"
                recording_action = f'<a href="/download?native_id={html.escape(native_id)}">{link_text}</a>'
            else:
                recording_action = '<span class="hint">(not ready)</span>'

            if status == "completed" and platform:
                t_cached = self.transcript_downloader.local_path(platform, native_id) is not None
                t_link_text = "Download (saved)" if t_cached else "Download"
                transcript_action = (
                    '<a href="/download_transcript?native_id={native_id}&platform={platform}">{text}</a>'
                ).format(native_id=html.escape(native_id), platform=html.escape(platform), text=t_link_text)
            else:
                transcript_action = '<span class="hint">(not ready)</span>'

            parts.append(
                "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
                    html.escape(native_id), html.escape(str(status)), recording_action, transcript_action
                )
            )
        parts.append("</table>")
        parts.append(
            '<p class="hint">Click Download to save a recording or transcript straight from the browser. '
            "Both are also saved automatically once the Slack workflow confirms a meeting's outcome -- or "
            "run <code>vexa-watch-recordings</code> (recordings only, on a schedule) / "
            "<code>vexa-get-transcript &lt;native_id&gt;</code> (transcripts, one at a time) by hand.</p>"
        )
        return "".join(parts)

    # -- cleanup ------------------------------------------------------------------------------

    @staticmethod
    def _wipe_dir(directory: Path) -> int:
        """Delete every file directly inside `directory` (recordings/transcripts + their ledgers
        and .master.json sidecars) -- not the directory itself, so RecordingDownloader/
        TranscriptDownloader don't have to recreate it on next use."""
        directory = Path(directory)
        if not directory.exists():
            return 0
        removed = 0
        for path in directory.iterdir():
            if path.is_file():
                try:
                    path.unlink()
                    removed += 1
                except OSError as exc:
                    print(f"[planner_ui] could not delete {path}: {exc}")
        return removed

    def _prune_dead_watch_state(self) -> int:
        """Remove "watching"/"prompted" entries for meetings that are already terminal or no
        longer resolvable at all -- a safety net for watches that should have been cleared by the
        normal outcome flow but weren't (e.g. a crash mid-report), not something the button needs
        to touch on a healthy run."""
        state = self.watch_state.read_all()
        status_cache: dict[str, bool] = {}

        def is_dead(meeting_id: str) -> bool:
            if meeting_id not in status_cache:
                try:
                    meeting = self.client.get_meeting(meeting_id)
                    status_cache[meeting_id] = meeting.status in ("completed", "failed")
                except VexaAPIError:
                    status_cache[meeting_id] = True  # can't resolve it anymore -- treat as dead
            return status_cache[meeting_id]

        pruned = 0
        for meeting_id in list(state.get("watching", {}).keys()):
            if is_dead(meeting_id):
                self.watch_state.remove_watch(meeting_id)
                pruned += 1
        for meeting_id in list(state.get("prompted", {}).keys()):
            if is_dead(meeting_id):
                self.watch_state.remove_prompted(meeting_id)
                pruned += 1
        return pruned

    def cleanup_all(self) -> str:
        """The planner UI's "Clean up" button -- a dev/test reset, not a production data-retention
        feature. Cancels every still-cancelable ("scheduled"/"idle") meeting in Vexa's own queue,
        wipes every local recording/transcript file, hides every terminal (completed/failed)
        meeting and its recording from this UI's own tables, and prunes dead watch-state entries.
        Never raises -- each step is independently guarded so one failure doesn't hide the others'
        results from the person who clicked the button."""
        lines: list[str] = []

        cancelled = 0
        try:
            for meeting in self.client.list_scheduled_meetings():
                if not meeting.id:
                    continue
                try:
                    self.client.delete_meeting(meeting.id)
                    cancelled += 1
                except VexaAPIError:
                    continue  # already claimed/terminal between listing and delete -- fine, skip
            lines.append(f"Cancelled {cancelled} planned meeting(s) from the queue.")
        except VexaAPIError as exc:
            lines.append(f"Could not list/cancel planned meetings: {exc}")

        # Vexa has no "delete a completed/failed meeting or recording" endpoint, so a terminal
        # meeting stays in GET /meetings and GET /recordings forever -- there's nothing to cancel
        # or delete on Vexa's side for these. Instead, remember their ids locally and have
        # render_meeting_queue()/render_recordings() filter them out, so the button still actually
        # empties the tables the person is looking at.
        try:
            terminal_ids = {
                m.id for m in self.client.list_meetings() if m.id and m.status in ("completed", "failed")
            }
            recording_meeting_ids = {r.meeting_id for r in self.client.list_recordings() if r.meeting_id}
            to_clear = terminal_ids | recording_meeting_ids
            self.watch_state.mark_meetings_cleared(to_clear)
            lines.append(f"Cleared {len(to_clear)} finished meeting(s)/recording(s) from the tables above.")
        except VexaAPIError as exc:
            lines.append(f"Could not clear finished meetings/recordings from view: {exc}")

        try:
            recordings_removed = self._wipe_dir(self.settings.recording_dir)
            lines.append(f"Deleted {recordings_removed} local recording file(s).")
        except Exception as exc:  # noqa: BLE001 -- report, don't let it block the remaining steps
            lines.append(f"Could not clear recordings: {exc}")

        try:
            transcripts_removed = self._wipe_dir(self.settings.transcript_dir)
            lines.append(f"Deleted {transcripts_removed} local transcript file(s).")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"Could not clear transcripts: {exc}")

        try:
            pruned = self._prune_dead_watch_state()
            noun = "entry" if pruned == 1 else "entries"
            lines.append(f"Pruned {pruned} dead watch-state {noun}.")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"Could not prune watch state: {exc}")

        return "\n".join(lines)

    def resolve_recording_id_for_native_id(self, native_id: str) -> str | None:
        meeting_refs = self._meeting_ref_map()
        internal_id = next((i for i, (n, _p) in meeting_refs.items() if n == native_id), None)
        if internal_id is None:
            return None
        try:
            rows = self.client.list_recordings()
        except VexaAPIError:
            return None
        rec = self._pick_recording_for_meeting(internal_id, rows)
        return rec.id if rec and rec.status == "completed" else None

    @staticmethod
    def local_to_utc_iso(value: str) -> str:
        # value from <input type="datetime-local">, e.g. "2026-08-07T15:00"
        local_dt = datetime.strptime(value, "%Y-%m-%dT%H:%M")
        local_dt = local_dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
        return local_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def page(self, message_html: str = "") -> str:
        return PAGE_TEMPLATE.format(message=message_html, queue=self.render_meeting_queue(), recordings=self.render_recordings())

    def serve_forever(self, port: int = 8787) -> None:
        handler_cls = type("_BoundHandler", (_PlannerRequestHandler,), {})
        server = ThreadingHTTPServer(("127.0.0.1", port), handler_cls)
        server.planner = self  # type: ignore[attr-defined] -- bridges into the Handler
        print(f"Vexa meeting planner UI running at http://localhost:{port}  (Ctrl+C to stop)")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


class _PlannerRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args) -> None:  # quieter default logging
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    @property
    def planner(self) -> PlannerUIServer:
        return self.server.planner  # type: ignore[attr-defined]

    def _render(self, message_html: str = "") -> None:
        body = self.planner.page(message_html).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_fragment(self, fragment_html: str) -> None:
        body = fragment_html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in ("/", ""):
            self._render()
        elif parsed.path == "/download":
            self._handle_download(parse_qs(parsed.query))
        elif parsed.path == "/download_transcript":
            self._handle_download_transcript(parse_qs(parsed.query))
        elif parsed.path == "/fragment/queue":
            self._send_fragment(self.planner.render_meeting_queue())
        elif parsed.path == "/fragment/recordings":
            self._send_fragment(self.planner.render_recordings())
        else:
            self.send_response(404)
            self.end_headers()

    def _handle_download(self, query: dict) -> None:
        native_id = (query.get("native_id") or [""])[0].strip()
        if not native_id:
            self.send_response(400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Missing native meeting id")
            return

        recording_id = self.planner.resolve_recording_id_for_native_id(native_id)
        if not recording_id:
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(f"No completed recording found for meeting {native_id}".encode())
            return

        try:
            path = self.planner.downloader.local_path(recording_id) or self.planner.downloader.download(recording_id)
        except Exception as exc:  # noqa: BLE001 -- reported straight to the browser
            self.send_response(502)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(f"Could not fetch recording {recording_id}: {exc}".encode())
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
        self.send_header("Content-Length", str(path.stat().st_size))
        self.end_headers()
        with open(path, "rb") as f:
            self.wfile.write(f.read())

    def _handle_download_transcript(self, query: dict) -> None:
        native_id = (query.get("native_id") or [""])[0].strip()
        platform = (query.get("platform") or [""])[0].strip()
        if not native_id or not platform:
            self.send_response(400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Missing native meeting id or platform")
            return

        # Transcripts are keyed directly by (platform, native_id) -- no numeric-id lookup needed
        # here the way /download resolves a recording_id first.
        try:
            path = self.planner.transcript_downloader.local_path(platform, native_id)
            if path is None:
                _transcript, path = self.planner.transcript_downloader.download(platform, native_id)
        except Exception as exc:  # noqa: BLE001 -- reported straight to the browser
            self.send_response(502)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(f"Could not fetch transcript for {platform}/{native_id}: {exc}".encode())
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
        self.send_header("Content-Length", str(path.stat().st_size))
        self.end_headers()
        with open(path, "rb") as f:
            self.wfile.write(f.read())

    def _handle_delete_meeting(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        fields = parse_qs(self.rfile.read(length).decode())
        meeting_id = (fields.get("meeting_id") or [""])[0].strip()
        if not meeting_id:
            self._render('<div class="msg err">Missing meeting id.</div>')
            return
        try:
            self.planner.client.delete_meeting(meeting_id)
        except VexaAPIError as exc:
            # Most likely a 409 -- the record stopped being deletable between page render and
            # click (e.g. auto-join fired, or someone dispatched it another way meantime).
            msg = f'<div class="msg err">Could not delete meeting {html.escape(meeting_id)}: {html.escape(str(exc))}</div>'
        else:
            msg = f'<div class="msg ok">Deleted meeting {html.escape(meeting_id)}.</div>'
        self._render(msg)

    def _handle_stop_bot(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        fields = parse_qs(self.rfile.read(length).decode())
        platform = (fields.get("platform") or [""])[0].strip()
        native_id = (fields.get("native_id") or [""])[0].strip()
        if not platform or not native_id:
            self._render('<div class="msg err">Missing platform or native id.</div>')
            return
        try:
            self.planner.client.stop_bot(platform, native_id)
        except VexaAPIError as exc:
            msg = f'<div class="msg err">Could not stop bot for {html.escape(native_id)}: {html.escape(str(exc))}</div>'
        else:
            msg = f'<div class="msg ok">Stop requested for {html.escape(native_id)}.</div>'
        self._render(msg)

    def _handle_plan(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        fields = parse_qs(self.rfile.read(length).decode())
        meeting_url = (fields.get("meeting_url") or [""])[0].strip()
        scheduled_at_local = (fields.get("scheduled_at") or [""])[0].strip()
        title = (fields.get("title") or [""])[0].strip()
        silence_minutes = (fields.get("silence_minutes") or [""])[0].strip()

        if not meeting_url or not scheduled_at_local:
            self._render('<div class="msg err">Meeting link and date/time are both required.</div>')
            return
        try:
            scheduled_at = self.planner.local_to_utc_iso(scheduled_at_local)
        except ValueError:
            self._render('<div class="msg err">Could not parse that date/time.</div>')
            return

        silence_value = None
        if silence_minutes:
            try:
                silence_value = float(silence_minutes)
            except ValueError:
                self._render('<div class="msg err">Silence minutes must be a number.</div>')
                return

        try:
            meeting = self.planner.client.plan_meeting(meeting_url, scheduled_at, title=title or None, leave_after_silence_minutes=silence_value)
        except VexaAPIError as exc:
            msg = f'<div class="msg err">Planning failed: {html.escape(str(exc))}</div>'
        else:
            msg = (
                '<div class="msg ok">Registered for {} UTC — no auto-join. '
                "The Slack workflow will prompt to send Vexa closer to start time."
                "\n{}</div>"
            ).format(html.escape(scheduled_at), html.escape(json.dumps(meeting.raw, indent=2)))
        self._render(msg)

    def _handle_cleanup(self) -> None:
        summary = self.planner.cleanup_all()
        msg = '<div class="msg ok">Cleanup complete.\n{}</div>'.format(html.escape(summary))
        self._render(msg)

    def do_POST(self) -> None:
        if self.path == "/delete_meeting":
            self._handle_delete_meeting()
        elif self.path == "/stop_bot":
            self._handle_stop_bot()
        elif self.path == "/plan":
            self._handle_plan()
        elif self.path == "/cleanup":
            self._handle_cleanup()
        else:
            self.send_response(404)
            self.end_headers()


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8787
    PlannerUIServer.from_settings().serve_forever(port)


if __name__ == "__main__":
    main()

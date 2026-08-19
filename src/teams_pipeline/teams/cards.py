"""
TeamsCardFormatter -- builds the HTML message bodies posted into Teams for the manual-recording
pipeline (just meeting summaries and failure notices now -- see workflow.py's module docstring).

Kept the class name `TeamsCardFormatter`/module path `cards.py` even though there are no cards
(there never were, since the Bot-Framework pivot) and no prompt/dispatch/outcome messages anymore
(since the "no more Vexa dispatch" pivot) -- purely to keep bot.py/workflow.py's imports stable
across both pivots, not a statement that this builds cards.
"""

from __future__ import annotations


class TeamsCardFormatter:
    @staticmethod
    def _lines_to_html(lines: list[str]) -> str:
        return "<br>".join(lines)

    @staticmethod
    def detail_lines(title: str, id_display: str) -> list[str]:
        return [f"\U0001f4c5 <b>{title}</b>", f"\U0001f194 Meeting: {id_display}"]

    @classmethod
    def summary_message(cls, *, title: str, id_display: str, summary_text: str, action_items: list[str] | None = None) -> str:
        lines = cls.detail_lines(title, id_display)
        lines.append(f"\U0001f4dd <b>Meeting summary</b> — \"{title}\"")
        lines.append(summary_text)
        if action_items:
            lines.append("<b>Action items:</b>")
            lines.extend(f"• {item}" for item in action_items)
        return cls._lines_to_html(lines)

    @classmethod
    def summary_failed_message(cls, *, title: str, id_display: str, error: str) -> str:
        lines = cls.detail_lines(title, id_display)
        lines.append(f"⚠️ <b>Could not generate a summary</b> — \"{title}\": {error}")
        return cls._lines_to_html(lines)

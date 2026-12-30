"""Read daily choices for the writer from their accepted branch, without editing a save."""

from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from typing import Any, Optional

Record = dict[str, Any]


def _start_date(timeline: Record, today: int) -> Optional[date]:
    try:
        if timeline.get("start_date"):
            return date.fromisoformat(timeline["start_date"])
        return date.fromisoformat(timeline["current_date"]) - timedelta(days=today)
    except (TypeError, KeyError, ValueError, OverflowError):
        return None


def _matches_source(day: Record, start: Optional[date]) -> bool:
    if "story_date" in day:
        try:
            actual = date.fromisoformat(day["story_date"])
        except (ValueError, TypeError):
            return False
        if start is not None and (actual - start).days != day["day_index"]:
            return False
    evidence = day.get("world_projection_identity")
    if isinstance(evidence, dict):
        # A deliberate prose edit does not invalidate a saved choice. A pointer
        # to a different day or event revision cannot establish its origin.
        for key in ("event_id", "revision", "day_index"):
            if key in evidence and (
                type(day.get(key)) is not type(evidence[key]) or day.get(key) != evidence[key]
            ):
                return False
    return True


def _selected_text(day: Record) -> str:
    choice = day.get("choice")
    if isinstance(choice, str):
        return choice.strip()
    if "choice_option_index" in day:
        index, options = day["choice_option_index"], day.get("options")
        if type(index) is not int or not isinstance(options, list) or not 0 <= index < len(options):
            return ""
        option = options[index]
        text = option.get("text") if isinstance(option, dict) else option
        return text.strip() if isinstance(text, str) else ""
    alias = day.get("choice_text") if "choice" not in day else ""
    return alias.strip() if isinstance(alias, str) else ""


def writing_days(timeline: Record, history: list[Record]) -> list[Record]:
    """Return dated, settled copies. Pending enrichment does not undo settlement."""
    today = timeline.get("day_index")
    if timeline.get("version") != 2 or type(today) is not int or today <= 0:
        return []
    start = _start_date(timeline, today)
    days = [
        day for day in history
        if isinstance(day, dict) and day.get("status", "committed") == "committed"
        and type(day.get("day_index")) is int and 0 <= day["day_index"] < today
    ]
    # An old anonymous mirror may carry several genuine actions on one date.
    # Native days have one choice. Do not guess between conflicting versions.
    counts = Counter(day["day_index"] for day in days)
    named = {day["day_index"] for day in days if day.get("event_id")}
    result = []
    for day in sorted(days, key=lambda d: d["day_index"]):
        if day["day_index"] in named and counts[day["day_index"]] > 1:
            continue
        if not _matches_source(day, start):
            continue
        item = dict(day, choice=_selected_text(day))
        item.pop("choice_text", None)
        item.setdefault("event_description", day.get("story_text") or day.get("full_story") or "")
        result.append(item)
    return result

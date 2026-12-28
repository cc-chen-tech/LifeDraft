"""Read legacy summaries and repair invalid daily milestones without replaying choices."""

from copy import deepcopy
from typing import Any, Optional

from src.ai.summary_quality import usable_summary
from src.game.daily_timeline import is_daily_timeline, narrative_week
from src.game.state import PlayerState
from src.services.life_history import is_completed_day, weekly_originals

Record = dict[str, Any]


def summary_text(entry: Any) -> str:
    """Legacy years contain nested periods, and periods may have combined_summary only."""
    if isinstance(entry, str):
        return entry.strip() if usable_summary(entry) else ""
    if not isinstance(entry, dict):
        return ""
    for field in ("summary", "summary_text"):
        value = entry.get(field)
        if isinstance(value, str) and usable_summary(value):
            return value.strip()
    children = entry.get("summaries")
    if isinstance(children, list) and children:
        return "\n".join(text for item in children if (text := summary_text(item)))
    combined = entry.get("combined_summary")
    if not isinstance(combined, str):
        return ""
    return summary_text(combined)


def end_week(entry: Any) -> int:
    """Inclusive end week, or -1 when the archive has no usable date."""
    if not isinstance(entry, dict):
        return -1
    if "end_day" in entry:
        day = entry["end_day"]
        return day // 7 if type(day) is int and day >= 0 else -1
    week = entry.get("end_week", entry.get("week"))
    if type(week) is not int or week < 0:
        return -1
    # RoundFinalizer records the next week on nested monthly and annual rows.
    if "end_week" not in entry and ("summaries" in entry or "combined_summary" in entry):
        return week - 1
    return week


def year_boundary(entry: Any) -> int:
    """Week containing the first day after an archived year."""
    if isinstance(entry, dict) and type(day := entry.get("end_day")) is int and day >= 0:
        return (day + 1) // 7
    return end_week(entry) + 1


def historical_distance(state: PlayerState, entry: Record) -> int:
    """An annual review can be complete before the next week rolls over."""
    week = end_week(entry)
    if week < 0:
        return 0
    if "end_day" in entry and is_daily_timeline(state):
        today = (state.timeline or {}).get("day_index")
        if type(today) is not int or today <= entry["end_day"]:
            return 0
        return max(1, today // 7 - week)
    return max(0, narrative_week(state) - week)


def latest_summary(state: PlayerState, entries: list[Any]) -> Optional[str]:
    for entry in reversed(entries):
        # Undated prose was valid in the original weekly format.
        if isinstance(entry, dict) and any(key in entry for key in ("end_day", "end_week", "week")):
            if not historical_distance(state, entry):
                continue
        if text := summary_text(entry):
            return text
    return None


def weekly_year_material(entries: list[Any], start: int, stop: int) -> list[Record]:
    """Read both explicit ranges and closed four-week groups in a v1 year."""
    result = []
    for entry in entries:
        if not isinstance(entry, dict) or "end_day" in entry:
            continue
        first = entry.get("start_week", end_week(entry) - 3)
        if type(first) is not int or not start <= first < stop or end_week(entry) >= stop:
            continue
        if text := summary_text(entry):
            result.append({**entry, "start_week": first, "summary": text})
    return sorted(result, key=lambda item: item["start_week"])


def stored_period(history: list[Record], end: int, yearly: bool) -> Optional[Record]:
    """Accept v2 rows from before versions or explicit start days were saved."""
    start = max(0, end + 1 - (365 if yearly else 28))
    candidates = (
        item for item in history
        if isinstance(item, dict)
            and item.get("timeline_version", 2) == 2
            and type(item.get("end_day")) is int
            and item.get("end_day") == end
            and type(item.get("start_day", start)) is int
            and item.get("start_day", start) == start
            and usable_summary(item.get("summary"))
    )
    return max(
        candidates, default=None,
        key=lambda row: ("timeline_version" in row, "start_day" in row),
    )


def needs_period_repair(state: PlayerState, record: Record) -> bool:
    milestones = record.get("summary_milestones") or []
    end = record.get("day_index")
    if type(end) is not int or not is_completed_day(state, record):
        return False
    yearly = "yearly" in milestones
    if not yearly and "long_term" not in milestones:
        return False
    history = state.yearly_summaries if yearly else state.four_week_summaries
    return stored_period(history, end, yearly) is None


def store_period(history: list[Record], item: Record) -> None:
    """Replace placeholders in place chronologically, retaining unrelated and v1 rows."""
    end = item["end_day"]
    history[:] = [
        row
        for row in history
        if not (
            isinstance(row, dict) and row.get("timeline_version", 2) == 2 and row.get("end_day") == end
        )
    ]
    index = next(
        (
            i
            for i, row in enumerate(history)
            if isinstance(row, dict) and type(row.get("end_day")) is int and row["end_day"] > end
        ),
        len(history),
    )
    history.insert(index, deepcopy(item))


def decision_material(decisions: list[Record], language: str) -> list[str]:
    """Preserve the complete source and choice for older summary entry points."""
    label = "选择" if language == "zh" else "Choice"
    rows = []
    for decision in decisions:
        story, continuation, choice = weekly_originals(decision)
        line = "\n".join(
            str(item)
            for item in (story or decision.get("event"), continuation, f"{label}: {choice}" if choice else "",
                         decision.get("transition_text"))
            if item
        )
        if line:
            rows.append(line)
    return rows

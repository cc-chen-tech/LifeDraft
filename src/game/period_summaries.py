"""Read legacy summaries and repair invalid daily milestones without replaying choices."""

from copy import deepcopy
from typing import Any, Optional

from src.ai.summary_quality import usable_summary
from src.game.state import PlayerState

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


def end_week(entry: Record) -> int:
    if type(entry.get("end_day")) is int:
        return int(entry["end_day"]) // 7
    return int(entry.get("end_week", entry.get("week", 0)) or 0)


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
    if type(end) is not int or end < 0:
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
        story = decision.get("event_description") or decision.get("event") or decision.get("story")
        continuation = decision.get("story_continuation") or decision.get("continuation")
        choice = decision.get("choice")
        line = "\n".join(
            str(item)
            for item in (story, continuation, f"{label}: {choice}" if choice else "",
                         decision.get("transition_text"))
            if item
        )
        if line:
            rows.append(line)
    return rows

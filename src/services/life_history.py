"""Read completed story records without modifying the game's live state."""

from collections import defaultdict
from typing import Any, Optional

from src.game.daily_timeline import legacy_position_day_index


def _index(value: object) -> bool:
    return type(value) is int and value >= 0


def _records(player: Any, name: str) -> list[dict[str, Any]]:
    value = player.get(name) if isinstance(player, dict) else getattr(player, name, None)
    return (
        [record for record in value if isinstance(record, dict)] if isinstance(value, list) else []
    )


def completed_days(player: Any) -> list[dict[str, Any]]:
    days = (r for r in _records(player, "day_history") if _index(r.get("day_index")))
    return sorted(days, key=lambda r: r["day_index"])


def _original(record: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _review_fields(record: dict[str, Any], item: dict[str, Any]) -> None:
    index = record.get("choice_option_index")
    if _index(index):
        item.setdefault("choice_option_index", index)
    effects = record.get("effects_applied", record.get("effects"))
    if isinstance(effects, dict):
        item.setdefault("effects", {
            name: effects[name] for name in ("energy", "knowledge", "mood")
            if type(effects.get(name)) is int
        })


def _weekly_history(player: Any, for_review: bool) -> list[dict[str, Any]]:
    # The same round can be represented in all three lists. Match by occurrence
    # as well as position for early saves without an explicit round number.
    rounds: dict[tuple[int, int, int], dict[str, Any]] = {}
    for name in ("round_history", "story_history", "decision_history"):
        seen: dict[tuple[int, int], int] = defaultdict(int)
        for record in _records(player, name):
            week, turn = record.get("week", 0), record.get("round", 0)
            if not _index(week) or not _index(turn):
                continue
            position = week, turn, seen[week, turn]
            seen[week, turn] += 1
            item = rounds.setdefault(position, {"week": week, "round": turn})
            if for_review:
                _review_fields(record, item)
                if record.get("summary"):
                    item.setdefault("legacy_summary", record["summary"])
            # decision_history.event is only the first 200 characters.
            for key, text in (
                ("story_text", _original(record, "event_description", "story", "event")),
                ("continuation", _original(record, "story_continuation", "continuation")),
                ("choice_text", _original(record, "choice")),
            ):
                if text:
                    item.setdefault(key, text)
    entries = []
    for _, item in sorted(rounds.items()):
        continuation = item.pop("continuation", "")
        item["story_text"] = "\n".join(filter(None, (item.get("story_text"), continuation)))
        if item["story_text"] or item.get("choice_text") or item.get("legacy_summary"):
            entries.append(item)
    return entries


def life_history(
    player: Any, weeks: Optional[int] = None, *, for_review: bool = False
) -> list[dict[str, Any]]:
    """Daily records supersede the mirrored weekly history of migrated saves."""
    weekly = _weekly_history(player, for_review)
    entries = []
    # Migration only projects round_history. Older story-only chapters and
    # missing choices/continuations can survive exclusively in the v1 lists.
    legacy: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for item in weekly:
        legacy[legacy_position_day_index(item["week"], item["round"])].append(item)
    first_native: Optional[int] = None
    for day in completed_days(player):
        story = _original(day, "event_description")
        original = _original(day, "legacy_event_description")
        resumed = _original(day, "legacy_story_continuation")
        migrated = "\n\n".join(filter(None, (original, resumed)))
        story = story or migrated
        choice = _original(day, "choice")
        continuation = _original(day, "story_continuation")
        index = day["day_index"]
        details: dict[str, Any] = {}
        if for_review:
            _review_fields(day, details)
        if "legacy_week" in day or "legacy_event_description" in day:
            if for_review:
                details["legacy"] = True
                if day.get("summary"):
                    details["legacy_summary"] = day["summary"]
            if legacy.get(index):
                mirror = legacy[index].pop(0)
                if for_review:
                    _review_fields(mirror, details)
                    if mirror.get("legacy_summary"):
                        details.setdefault("legacy_summary", mirror["legacy_summary"])
                # Only fill gaps in the migration, never overwrite a later edit.
                if story == migrated and not (original and resumed):
                    full = mirror["story_text"]
                    if not story or full.startswith(story + "\n") or full.endswith("\n" + story):
                        story = full
                choice = choice or mirror.get("choice_text", "")
        elif story or choice or continuation:
            first_native = index if first_native is None else first_native
        if not (story or choice or continuation or details.get("legacy_summary")):
            continue
        entries.append(
            {
                "week": index // 7,
                "day_index": index,
                "story_date": _original(day, "story_date"),
                "story_text": "\n".join(filter(None, (story, continuation))),
                "choice_text": choice,
                "transition_text": _original(day, "transition_text"),
                **details,
            }
        )
    if not entries:
        entries = weekly
    elif legacy:
        # An unmarked native day supersedes any stale weekly snapshot at or
        # beyond that position (for example a branch opened after rewinding).
        for index, missing in legacy.items():
            if first_native is None or index < first_native:
                entries.extend(missing)
        entries.sort(
            key=lambda item: (
                item["day_index"]
                if "day_index" in item
                else legacy_position_day_index(item["week"], item["round"])
            )
        )
    if weeks:
        distinct = list(dict.fromkeys(item["week"] for item in entries))
        if len(distinct) > weeks:
            entries = [item for item in entries if item["week"] >= distinct[-weeks]]
    return entries

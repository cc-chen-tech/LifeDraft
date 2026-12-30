"""Read completed story records without modifying the game's live state."""

from collections import defaultdict, deque
from typing import Any, Optional

from src.game.daily_timeline import DAILY_TIMELINE_VERSION, legacy_position_day_index, weekly_slot
from src.game.effects import normalize_resource_effects

# A missing occurrence excludes every weekly mirror at a native day's position.
ExcludedRounds = set[tuple[int, Optional[int]]]


def _index(value: object) -> bool:
    return type(value) is int and value >= 0


def _records(player: Any, name: str) -> list[dict[str, Any]]:
    value = player.get(name) if isinstance(player, dict) else getattr(player, name, None)
    return (
        [record for record in value if isinstance(record, dict)] if isinstance(value, list) else []
    )


def is_completed_day(player: Any, record: dict[str, Any]) -> bool:
    """The clock points at the next choice. Enrichment can still be pending."""
    index = record.get("day_index")
    if type(index) is not int or index < 0 or record.get("status", "committed") != "committed":
        return False
    timeline = player.get("timeline") if isinstance(player, dict) else getattr(player, "timeline", None)
    if isinstance(timeline, dict) and timeline.get("version") == DAILY_TIMELINE_VERSION:
        limit = timeline.get("day_index")
        if type(limit) is int and limit >= 0:
            if index == limit and "legacy_week" in record:
                # V1 can still display the selected round until the next
                # event loads. Its recorded choice proves settlement.
                return bool(_original(record, "choice" if "choice" in record else "choice_text"))
            return index < limit
    return True


def _original(record: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def weekly_originals(record: dict[str, Any]) -> tuple[str, str, str]:
    """Read the full originals. The legacy event field can be a short excerpt."""
    return (
        _original(record, "event_description", "story", "story_text"),
        _original(record, "story_continuation", "continuation"),
        _original(record, "choice", "choice_text"),
    )


def _superseded_prose(day: dict[str, Any], body: str, ending: str) -> bool:
    """Keep a standalone synopsis unless there is evidence its original was replaced."""
    if ending and "story_continuation" in day:
        if _original(day, "story_continuation").strip() != ending.strip():
            return True
    return (
        bool(body or _original(day, "legacy_story_continuation"))
        and "event_description" in day and not _original(day, "event_description")
    )


def _projected_day(day: dict[str, Any], source: dict[str, Any]) -> dict[str, Any]:
    """Recover fields older migrations dropped, without undoing later edits."""
    result = day.copy()
    if source.get("status", "committed") != "committed":
        result["status"] = source["status"]
    event, continuation, choice = weekly_originals(source)
    # V1 projected only the canonical round fields. A matching blank
    # placeholder may still have a story or decision in a different list.
    if "legacy_event_description" in day and "legacy_story_continuation" in day:
        if (
            not _original(day, "choice")
            and day.get("choice") == source.get("choice", "")
            and "choice_text" not in day
        ):
            result.pop("choice", None)
        if (
            day.get("event_description") == day["legacy_event_description"] == day["legacy_story_continuation"] == ""
            and not _original(source, "event_description", "story_continuation")
            and "story_text" not in day
        ):
            result.pop("event_description")
    if _superseded_prose(result, event, continuation):
        result.pop("summary", None)
    if choice and "choice" not in result and "choice_text" not in day:
        result["choice"] = choice
    result["transition_text"] = _original(day, "transition_text") or _original(source, "transition_text")
    # V1 stripped each original separately when projecting them to a single
    # day. Restore the exact originals only when the projection still agrees.
    projected = "\n\n".join(filter(None, (event.strip(), continuation.strip())))
    if projected and projected == _original(day, "event_description"):
        result["event_description"] = "\n\n".join(filter(None, (event, continuation)))
        result["legacy_event_description"] = event
        result["legacy_story_continuation"] = continuation
    return result


def _day_view(record: dict[str, Any]) -> dict[str, Any]:
    """Normalize a read copy. Explicit clears supersede the old field names."""
    view = record.copy()
    for field, alias in (
        ("event_description", "story_text"),
        ("choice", "choice_text"),
        ("story_continuation", "continuation"),
    ):
        if alias in view:
            view.setdefault(field, _original(view, alias))
            del view[alias]
    original = _original(view, "legacy_event_description")
    ending = _original(view, "legacy_story_continuation")
    if _superseded_prose(
        record, original or _original(record, "story_text"), ending or _original(record, "continuation")
    ):
        view.pop("summary", None)
    if "story_continuation" in view:
        # V1 joined both parts. Replace the old ending only on an exact
        # projection, never by trimming prose a player has since edited.
        projected = "\n\n".join(filter(None, (original, ending)))
        if ending and "legacy_event_description" in view and view.get("event_description") == projected:
            if original:
                view["event_description"] = original
            else:
                # Only the ending was projected. Its opening may live in story_history.
                del view["event_description"]
        view.pop("legacy_story_continuation", None)
    return view


def _weekly_position(row: dict[str, Any]) -> Optional[tuple[int, int]]:
    # Use the same key when consuming projected records and their weekly
    # mirrors. Dropping only one occurrence shifts every later choice.
    week, turn = row.get("week", 0), row.get("round", 0)
    if isinstance(week, bool) or isinstance(turn, bool):
        return None
    slot = weekly_slot(week, turn)
    return slot if slot is not None and min(slot) >= 0 else None


def _day_archive(player: Any) -> tuple[list[dict[str, Any]], ExcludedRounds]:
    days = []
    excluded: ExcludedRounds = set()
    seen: dict[int, int] = defaultdict(int)
    originals: dict[int, deque[dict[str, Any]]] = defaultdict(deque)
    for source in _records(player, "round_history"):
        slot = _weekly_position(source)
        if slot is not None:
            originals[legacy_position_day_index(*slot)].append(source)
    for record in _records(player, "day_history"):
        index = record.get("day_index")
        if type(index) is not int or index < 0:
            continue
        occurrence = None
        if "legacy_week" in record:
            occurrence = seen[index]
            seen[index] += 1
            if originals.get(index):
                record = _projected_day(record, originals[index].popleft())
        if not is_completed_day(player, record):
            excluded.add((index, occurrence))
            continue
        days.append(_day_view(record))
    return sorted(days, key=lambda r: r["day_index"]), excluded


def completed_days(player: Any) -> list[dict[str, Any]]:
    return _day_archive(player)[0]


def _review_fields(record: dict[str, Any], item: dict[str, Any]) -> None:
    index = record.get("choice_option_index")
    if _index(index):
        item.setdefault("choice_option_index", index)
    effects = record.get("effects_applied", record.get("effects"))
    if isinstance(effects, dict):
        item.setdefault("effects", normalize_resource_effects(effects))


def _weekly_history(player: Any, for_review: bool, excluded: ExcludedRounds) -> list[dict[str, Any]]:
    # The same round can be represented in all three lists. Match by occurrence
    # as well as position for early saves without an explicit round number.
    from src.game.weekly_records import visible_weekly_history

    view = visible_weekly_history(player)
    rounds: dict[tuple[int, int, int], dict[str, Any]] = {}
    for name in ("round_history", "story_history", "decision_history"):
        seen: dict[tuple[int, int], int] = defaultdict(int)
        for record in _records(view if name in view else player, name):
            slot = _weekly_position(record)
            if slot is None:
                continue
            week, turn = slot
            position = week, turn, seen[week, turn]
            seen[week, turn] += 1
            # Never restore a retracted chapter from another copy. Keep its
            # ordinal so a later turn on the same date still matches once.
            index = legacy_position_day_index(week, turn)
            if record.get("status", "committed") != "committed":
                if name == "round_history":
                    excluded.add((index, position[2]))
                continue
            if (index, None) in excluded or (index, position[2]) in excluded:
                continue
            item = rounds.setdefault(position, {"week": week, "round": turn})
            if for_review:
                _review_fields(record, item)
                if record.get("summary"):
                    item.setdefault("legacy_summary", record["summary"])
            if excerpt := _original(record, "event"):
                item.setdefault("event", excerpt)
            if transition := _original(record, "transition_text"):
                item.setdefault("transition_text", transition)
            for key, text in zip(("story_text", "continuation", "choice_text"), weekly_originals(record)):
                if text:
                    item.setdefault(key, text)
    # Defer joining and dropping empty slots until each projected day has
    # consumed its own occurrence. A later same-date round must not move up.
    for item in rounds.values():
        item.setdefault("story_text", item.pop("event", ""))
    return [item for _, item in sorted(rounds.items())]


def _weekly_entries(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    entries = []
    for item in items:
        item["story_text"] = "\n".join(filter(None, (item["story_text"], item.pop("continuation", ""))))
        if item["story_text"] or item.get("choice_text") or item.get("legacy_summary"):
            entries.append(item)
    return entries


def life_history(
    player: Any, weeks: Optional[int] = None, *, for_review: bool = False, keep_positions: bool = False
) -> list[dict[str, Any]]:
    """Daily records supersede the mirrored weekly history of migrated saves."""
    days, excluded = _day_archive(player)
    weekly = _weekly_history(player, for_review, excluded)
    entries = []
    # Migration only projects round_history. Older story-only chapters and
    # missing choices/continuations can survive exclusively in the v1 lists.
    legacy: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for item in weekly:
        legacy[legacy_position_day_index(item["week"], item["round"])].append(item)
    first_native: Optional[int] = None
    for day in days:
        story = _original(day, "event_description")
        original = _original(day, "legacy_event_description")
        resumed = _original(day, "legacy_story_continuation")
        migrated = "\n\n".join(filter(None, (original, resumed)))
        if "event_description" not in day:
            story = migrated
        choice = _original(day, "choice")
        transition = _original(day, "transition_text")
        continuation = _original(day, "story_continuation")
        index = day["day_index"]
        details: dict[str, Any] = {}
        if for_review:
            _review_fields(day, details)
        if "legacy_week" in day or "legacy_event_description" in day:
            if for_review:
                details["legacy"] = True
            if (for_review or keep_positions) and day.get("summary"):
                details["legacy_summary"] = day["summary"]
            if legacy.get(index):
                mirror = legacy[index].pop(0)
                if for_review:
                    _review_fields(mirror, details)
                if _superseded_prose(day, mirror["story_text"], mirror.get("continuation", "")):
                    details.pop("legacy_summary", None)
                elif for_review and mirror.get("legacy_summary"):
                    details.setdefault("legacy_summary", mirror["legacy_summary"])
                # Only fill gaps in the migration, never overwrite a later edit.
                if story == migrated and not (original and resumed) and (story or "event_description" not in day):
                    full = mirror["story_text"]
                    if "story_continuation" not in day and mirror.get("continuation"):
                        full = "\n".join(filter(None, (full, mirror["continuation"])))
                    if not story or full.startswith(story + "\n") or full.endswith("\n" + story):
                        story = full
                if "choice" not in day:
                    choice = mirror.get("choice_text", "")
                transition = transition or mirror.get("transition_text", "")
        elif any(key in day for key in ("event_description", "choice", "story_continuation")):
            first_native = index if first_native is None else first_native
        if not (keep_positions or story or choice or continuation or details.get("legacy_summary")):
            continue
        entries.append(
            {
                "week": index // 7,
                "day_index": index,
                "story_date": _original(day, "story_date"),
                "story_text": "\n".join(filter(None, (story, continuation))),
                "choice_text": choice,
                "transition_text": transition,
                **details,
            }
        )
    if not days:
        entries = _weekly_entries(weekly)
    elif legacy:
        # An unmarked native day supersedes any stale weekly snapshot at or
        # beyond that position (for example a branch opened after rewinding).
        for index, missing in legacy.items():
            if first_native is None or index < first_native:
                entries.extend(_weekly_entries(missing))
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

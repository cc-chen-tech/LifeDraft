"""Read daily choices for the writer from their accepted branch, without editing a save."""

from __future__ import annotations

import json
from datetime import date, timedelta
from itertools import groupby
from operator import itemgetter
from typing import Any, Mapping, Optional

from src.game.daily_timeline import legacy_position_day_index, weekly_slot

Record = dict[str, Any]
WeeklyPosition = tuple[Optional[int], Optional[int]]


def branch_history(history: Any, state: Any) -> list[Record]:
    """Select before grouping or trimming. Prompt copies cannot carry a save branch."""
    if not isinstance(history, list):
        return []
    branch = state.get("save_branch") if isinstance(state, Mapping) else getattr(
        state, "save_branch", None
    )
    result = []
    for row in history:
        if not isinstance(row, dict) or "save_branch" not in row:
            result.append(row)
        elif (row["save_branch"] or "original") == (branch or "original"):
            result.append({key: value for key, value in row.items() if key != "save_branch"})
    return result


def _start_date(timeline: Record, today: int) -> Optional[date]:
    try:
        if timeline.get("start_date"):
            return date.fromisoformat(timeline["start_date"])
        return date.fromisoformat(timeline["current_date"]) - timedelta(days=today)
    except (TypeError, KeyError, ValueError, OverflowError):
        return None


def _matches_source(day: Record, start: Optional[date]) -> bool:
    if "revision" in day and (type(day["revision"]) is not int or day["revision"] < 1):
        return False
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


def _selected_option_text(day: Record) -> str:
    index, options = day.get("choice_option_index"), day.get("options")
    if type(index) is not int or not isinstance(options, list) or not 0 <= index < len(options):
        return ""
    option = options[index]
    text = option.get("text") if isinstance(option, dict) else option
    return text.strip() if isinstance(text, str) else ""


def _selected_text(day: Record) -> str:
    choice = day.get("choice")
    if isinstance(choice, str):
        return choice.strip()
    if "choice_option_index" in day:
        return _selected_option_text(day)
    alias = day.get("choice_text") if "choice" not in day else ""
    return alias.strip() if isinstance(alias, str) else ""


def _weekly_position(week: Any, turn: Any) -> Optional[WeeklyPosition]:
    if isinstance(week, bool) or isinstance(turn, bool):
        return None
    # Missing coordinates date a round as zero but cannot identify slot zero.
    slot = weekly_slot(0 if week is None else week, 0 if turn is None else turn)
    if slot is None or min(slot) < 0:
        return None
    return (None if week is None else slot[0], None if turn is None else slot[1])


def _migrated_position(day: Record, index: int) -> Optional[WeeklyPosition]:
    # Native events can also be named day:N. Only a v1 projection carries
    # the original split prose and weekly position without a daily revision.
    if (
        day.get("event_id") != f"day:{index}"
        or "revision" in day or "world_projection_identity" in day
        or not {"legacy_week", "legacy_round", "story_date"}.issubset(day)
        or not isinstance(day.get("legacy_event_description"), str)
        or not isinstance(day.get("legacy_story_continuation"), str)
    ):
        return None
    slot = _weekly_position(day["legacy_week"], day["legacy_round"])
    return slot if slot is not None and legacy_position_day_index(*slot) == index else None


def _weekly_rows(state: Any, field: str) -> dict[WeeklyPosition, list[Record]]:
    rows = state.get(field) if isinstance(state, Mapping) else getattr(state, field, None)
    by_slot: dict[WeeklyPosition, list[Record]] = {}
    for row in branch_history(rows, state):
        if not isinstance(row, dict):
            continue
        slot = _weekly_position(row.get("week"), row.get("round"))
        if slot is not None:
            by_slot.setdefault(slot, []).append(row)
    return by_slot


def _weekly_mirror(row: Record, mirror: Record) -> Record:
    """Fill an occurrence's missing fields only when the available versions agree."""
    from src.services.life_history import weekly_originals

    if mirror.get("status", "committed") != "committed":
        return row
    update: Record = {}
    for key in ("event_id", "revision", "choice_option_index"):
        left, right = row.get(key), mirror.get(key)
        if left not in (None, "") and right not in (None, "") and left != right:
            return row
        if left in (None, "") and right not in (None, ""):
            # The next mirror must also agree with this one. The calendar's
            # event ID and revision remain independent of these comparisons.
            update[key] = right
    original, other = weekly_originals(row), weekly_originals(mirror)
    if any(a and b and a.strip() != b.strip() for a, b in zip(original, other)):
        return row
    # Old decisions often kept only the first 200 characters and "...".
    excerpts = [
        text.strip().removesuffix("...").removesuffix("…").strip()
        for text in (row.get("event"), mirror.get("event")) if isinstance(text, str)
    ]
    body = (original[0] or other[0]).strip() or max(excerpts, key=len, default="")
    if any(not body.startswith(prefix) for prefix in excerpts):
        return row
    for key, a, b in zip(("story", "continuation", "choice_text"), original, other):
        if not a and b:
            update[key] = b
    return {**row, **update}


def _weekly_text(day: Record, source: Record) -> Record:
    """Render one matched occurrence, keeping the calendar's own identity."""
    from src.services.life_history import life_history, weekly_originals

    # The archive's _projected_day and _day_view know how to split precisely
    # the original V1 join after an edit. Never let a different slot fill it.
    archive = {"day_history": [day], "round_history": [source] if source else []}
    entry, = life_history(archive, keep_positions=True)
    original = "\n\n".join(filter(None, (day["legacy_event_description"], day["legacy_story_continuation"])))
    if (
        not day.get("choice") and "choice_text" not in day and day.get("event_description") == original
        and "story_continuation" not in day and entry["choice_text"]
    ):
        day = dict(day, choice=entry["choice_text"])
    previous = weekly_originals(source)[1] or day["legacy_story_continuation"]
    ending = day.get("story_continuation", day.get("continuation", previous))
    return dict(
        day, event_description=entry["story_text"],
        legacy_story_continuation=ending if isinstance(ending, str) else "",
    )


def project_weekly_days(history: list[Record], state: Any) -> list[Record]:
    """Recover only confirmed weekly evidence, before prompt histories are trimmed."""
    history = branch_history(history, state)
    if not any(
        isinstance(day, dict) and "legacy_week" in day and "_weekly_slot_reused" not in day
        for day in history
    ):
        return history
    from src.game.weekly_records import _mirrors_original

    rounds = _weekly_rows(state, "round_history")
    mirrors = [_weekly_rows(state, field) for field in ("story_history", "decision_history")]
    originals: dict[tuple[WeeklyPosition, str, str], list[Record]] = {}
    for archive_slot, rows in rounds.items():
        for ordinal, row in enumerate(rows):
            # A partial mirror cannot establish which same-slot answer survived.
            for mirror in mirrors:
                copies = mirror.get(archive_slot, [])
                if len(copies) == len(rows):
                    row = _weekly_mirror(row, copies[ordinal])
            body = str(row.get("event_description") or "").strip()
            ending = str(row.get("story_continuation") or "").strip()
            originals.setdefault((archive_slot, body, ending), []).append(row)

    # Prompt contexts keep only the tail of round_history. Consume matching
    # occurrences from that end, including those already marked withdrawn.
    result = list(history)
    for position in reversed(range(len(history))):
        day = history[position]
        index = day.get("day_index") if isinstance(day, dict) else None
        if type(index) is not int or "_weekly_slot_reused" in day:
            continue
        slot = _migrated_position(day, index)
        if slot is None:
            continue
        # A calendar can omit the earlier owner of a weekly ledger ID. Cache
        # its uniqueness on the read copy so trimmed mirrors cannot rebind it.
        result[position] = day = dict(day, _weekly_slot_reused=len(rounds.get(slot, ())) > 1)
        key = slot, day["legacy_event_description"], day["legacy_story_continuation"]
        candidates = originals.get(key, [])
        # Missing calendar copies can be at either end. Prefer the actual
        # answer, reserving the corresponding occurrence even after an edit.
        action = dict(day, story_continuation="", continuation="")
        match = next((i for i in reversed(range(len(candidates))) if _mirrors_original(action, candidates[i])), -1)
        source = candidates.pop(match) if candidates else {}
        status = source.get("status", "committed")
        if day.get("status", "committed") != "committed":
            continue
        if status != "committed":
            # Clearing an answer is not an independent settlement.
            probe = action if action.get("choice") else dict(action, choice=source.get("choice", ""))
            if _mirrors_original(probe, source):
                result[position] = dict(day, status=status)
                continue
        result[position] = _weekly_text(day, source if match >= 0 and status == "committed" else {})
    return result


def history_with_pending_story(
    history: list[Record], state: Any, index: int, story: str,
) -> list[Record]:
    """Include the pending story in the replay window without inventing a choice."""
    result = []
    for day in project_weekly_days(history, state):
        if not isinstance(day, dict):
            continue
        if day.get("day_index") != index:
            result.append(day)
        elif _migrated_position(day, index) is not None:
            # The synthetic day:N belongs to the calendar slot. Remove it only
            # after matching the original, so both occurrences can be read.
            result.append({key: value for key, value in day.items() if key != "event_id"})
    result.append({"day_index": index, "event_description": story})
    return result


def _identical_receipts(copies: list[Record]) -> bool:
    """Only coalesce complete, identical native rows. Never pick a winner."""
    first = copies[0]
    option = _selected_option_text(first)
    choice = first.get("choice", option)
    if not (
        first.get("event_id") and type(first.get("revision")) is int and first["revision"] > 0
        and first.get("story_date") and first.get("event_description")
        and option and isinstance(choice, str) and choice.strip() == option
    ):
        return False
    # JSON keeps booleans distinct from option numbers. Compare every field,
    # including unselected options and the source of derived information.
    try:
        reference = json.dumps(first, sort_keys=True, allow_nan=False)
        return all(json.dumps(r, sort_keys=True, allow_nan=False) == reference for r in copies[1:])
    except (TypeError, ValueError, RecursionError):
        return False


def _has_daily_receipt(day: Record) -> bool:
    """A migrated weekly menu can settle beside a different legacy round."""
    identity = day.get("world_projection_identity")
    result = day.get("choice_result")
    after = result.get("next_timeline") if isinstance(result, dict) else None
    selected, options = day.get("choice_option_index"), day.get("options")
    return (
        isinstance(identity, dict) and bool(identity.get("event_id")) and bool(identity.get("source_hash"))
        and type(identity.get("revision")) is int and type(identity.get("day_index")) is int
        and type(selected) is int and isinstance(options, list) and 0 <= selected < len(options)
        and isinstance(after, dict) and after.get("version") == 2
        and type(after.get("day_index")) is int and after["day_index"] == day["day_index"] + 1
    )


def writing_days(timeline: Record, history: list[Record], state: Any = None) -> list[Record]:
    """Return dated, settled copies. Pending enrichment does not undo settlement."""
    today = timeline.get("day_index")
    if timeline.get("version") != 2 or type(today) is not int or today <= 0:
        return []
    # A malformed start date must not disable the source date check while
    # another consumer interprets the very same value as a calendar date.
    if timeline.get("start_date") is not None and not isinstance(timeline["start_date"], str):
        return []
    start = _start_date(timeline, today)
    days = [
        day for day in project_weekly_days(history, state)
        if isinstance(day, dict) and day.get("status", "committed") == "committed"
        and type(day.get("day_index")) is int and 0 <= day["day_index"] < today
    ]
    result = []
    by_date = itemgetter("day_index")
    for index, group in groupby(sorted(days, key=by_date), key=by_date):
        rows = list(group)
        # Anonymous mirrors may hold several actions. A named native day
        # has one choice, so a conflict cannot identify an accepted version.
        shared = len(rows) > 1 and any(row.get("event_id") for row in rows)
        if shared and _identical_receipts(rows):
            rows = rows[:1]
            shared = False
        if shared:
            migrated, native = [], []
            for row in rows:
                if _migrated_position(row, index) is not None:
                    migrated.append(row)
                else:
                    native.append(row)
            rows = migrated
            if len(native) == 1 and _has_daily_receipt(native[0]):
                rows.append(native[0])
        for day in rows:
            if not _matches_source(day, start):
                continue
            item = dict(day, choice=_selected_text(day))
            item.pop("choice_text", None)
            item.setdefault("event_description", day.get("story_text") or day.get("full_story") or "")
            if shared and "legacy_week" in day:
                # The synthetic day ID would collapse these occurrences in
                # the world context and attach facts from an unknown source.
                item = {key: item[key] for key in (
                    "day_index", "story_date", "event_description", "choice", "legacy_week",
                    "legacy_round", "_weekly_slot_reused",
                ) if key in item}
            result.append(item)
    return result

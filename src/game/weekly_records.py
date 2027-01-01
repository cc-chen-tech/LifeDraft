"""Weekly history can contain an unanswered draft as well as its settlement."""

from contextlib import contextmanager
from typing import Any, Iterator, Optional

from src.game.daily_timeline import is_daily_timeline, legacy_position_day_index, weekly_slot
from src.services.life_history import weekly_originals


_WEEKLY_LISTS = ("round_history", "decision_history", "story_history")


def _get(state: Any, key: str, default: Any = None) -> Any:
    # Read locked snapshots as stored. Rehydrating a v1 snapshot can project
    # it onto a different calendar, and a private load marker is never saved.
    return state.get(key, default) if isinstance(state, dict) else getattr(state, key, default)


def _has_weekly_replacement(
    state: Any, slot: tuple[int, int], old: dict[str, Any], *, checking_publication: bool,
) -> bool:
    """Only a distinct current menu or a later, unwithdrawn draft can resume."""
    current = _get(state, "current_event_data")
    empty_menu = isinstance(current, dict) and not current.get("options")
    if not isinstance(current, dict):
        history = _get(state, "round_history")
        current = history[-1] if isinstance(history, list) and history else None
        # The generator only resumes the last chapter with the exact cursor.
        if (
            not isinstance(current, dict) or current.get("status", "committed") != "committed"
            or (current.get("week"), current.get("round")) != slot
            or not isinstance(current.get("event_description"), str)
            or len(current["event_description"].strip()) <= 100
        ):
            return False
    old_id, new_id = old.get("event_id"), current.get("event_id")
    if (
        is_daily_timeline(state) and new_id == f"day:{legacy_position_day_index(*slot)}"
        and not (
            _get(state, "projected_weekly_slot") in (slot, list(slot))
            and _get(state, "projected_weekly_event_id") == new_id
        )
    ):
        # A revision without the original ID cannot supersede a withdrawal.
        if isinstance(old_id, str) and old_id.strip() == new_id:
            return False
        new_id = None
    if empty_menu:
        # Only the exact-publication reader may investigate an empty menu.
        # This does not authorize generation, settlement or speculation.
        from src.game.daily_generation_intent import pending_daily_choices

        return bool(
            checking_publication and isinstance(old_id, str) and old_id.strip()
            and isinstance(new_id, str) and new_id.strip() != old_id.strip()
            and pending_daily_choices(state) is not None
        )
    if isinstance(old_id, str) and old_id.strip() and isinstance(new_id, str) and new_id.strip():
        return old_id.strip() != new_id.strip() or (
            type(old.get("revision")) is int and type(current.get("revision")) is int
            and current["revision"] > old["revision"] > 0
        )
    # Some old decisions kept only the first 200 characters plus "...".
    # Neither an absent ID nor an omitted excerpt establishes a new draft.
    body = weekly_originals(current)[0].strip()
    original = weekly_originals(old)[0].strip()
    if original:
        return bool(body) and body != original
    excerpt = old.get("event")
    if not isinstance(excerpt, str):
        return False
    prefix = excerpt.strip().removesuffix("...").strip()
    return bool(body and prefix) and not body.startswith(prefix)


def weekly_action_recorded(row: dict[str, Any]) -> bool:
    """Neither prose nor a list of choices records the reader's answer."""
    _, continuation, choice = weekly_originals(row)
    index, result = row.get("choice_option_index"), row.get("choice_result")
    return (
        bool(choice or continuation) or row.get("is_custom") is True
        or (type(index) is int and index >= 0)
        or (isinstance(index, str) and index.strip().isdecimal())
        or (isinstance(result, dict) and bool(result))
        or (isinstance(row.get("effects_applied"), dict) and bool(row["effects_applied"]))
        or (
            isinstance(row.get("effects"), dict) and bool(row["effects"])
            and isinstance(row.get("effects_requested"), dict) and bool(row["effects_requested"])
        )
    )


def _in_slot(row: Any, slot: tuple[int, int]) -> bool:
    return isinstance(row, dict) and weekly_slot(row.get("week", 0), row.get("round", 0)) == slot


def weekly_history_blocks(state: Any, slot: tuple[int, int], *, checking_publication: bool = False) -> bool:
    """Consult all three records before restoring a menu next to an incomplete draft."""
    for key in _WEEKLY_LISTS:
        rows = _get(state, key)
        if not isinstance(rows, list):
            continue
        for row in reversed(rows):
            if not _in_slot(row, slot):
                continue
            if row.get("status") == "superseded":
                if not _has_weekly_replacement(state, slot, row, checking_publication=checking_publication):
                    return True
            elif weekly_action_recorded(row):
                return True
    return False


def weekly_draft_scene_key(
    state: Any, slot: tuple[int, int], *, settled_day: Optional[dict[str, Any]] = None,
) -> Optional[str]:
    """Require a keyed image when more than one story occupies a weekly slot."""
    from src.game.pending_weekly_scene import pending_weekly_scene
    from src.game.story_scene_version import matches_weekly_art, scene_version_key, story_text

    current = settled_day if settled_day is not None else _get(state, "current_event_data")
    body = story_text(current).strip() if isinstance(current, dict) else ""
    if not isinstance(current, dict) or not body:
        return None
    # Weekly settlement guards decide if a new choice is allowed. Older saves
    # can contain both a real decision and an unrelated unchosen picture.
    if settled_day is None and weekly_history_blocks(state, slot):
        return None
    if is_daily_timeline(state):
        timeline = _get(state, "timeline")
        marker = pending_weekly_scene({"timeline": timeline, "scene_versions": _get(state, "scene_versions")})
        # Previous releases could preserve the alternate in story_history
        # even after the accepted chapter had moved to day_history.
        index = (timeline if settled_day is None else settled_day).get("day_index")
        if (
            marker is None or marker.physical != slot or type(index) is not int or marker.day_index != index
            or marker.story_date != current.get("story_date")
            or marker.original_key != scene_version_key(current, marker.story_date)
        ):
            return None
    elif settled_day is not None:
        return None
    versions = _get(state, "scene_versions") or {}
    version = versions.get(f"{slot[0]}:{slot[1]}")
    if isinstance(version, str) and version:
        if matches_weekly_art(current, version, versions):
            return version
        if current.get("event_id") and type(current.get("revision")) is int:
            # An unrelated edit can have identical prose. Keep the event
            # identity even when the other draft is missing from history.
            return scene_version_key(current, None)
    for name in _WEEKLY_LISTS:
        for row in _get(state, name, []) or []:
            if not isinstance(row, dict) or weekly_slot(row.get("week", 0), row.get("round", 0)) != slot:
                continue
            old = weekly_originals(row)[0].strip()
            if not old and isinstance(row.get("event"), str):
                old = row["event"].strip()
            if old and old != body:
                # The normal weekly renderer uses the prose key for unedited
                # events. Persist it here to deny untagged or stale sidecars.
                return scene_version_key({"event_description": body}, None)
    return None


def _mirrors_original(day: dict[str, Any], row: dict[str, Any]) -> bool:
    # Some calendars omitted a draft or retained an independently answered copy.
    for field in ("event_description", "story_continuation"):
        key = "legacy_" + field
        if key in day and day[key] != str(row.get(field) or "").strip():
            return False
    # Migration copied only the canonical choice, never its choice_text alias.
    # Preserve any answer evidence that was not copied from this original.
    if day.get("choice", "") != row.get("choice", ""):
        return False
    if day.get("choice_option_index") not in (None, row.get("choice_option_index")):
        return False
    if day.get("effects_applied") and day["effects_applied"] != row.get("effects"):
        return False
    return not weekly_action_recorded(dict(day, choice="", choice_option_index=None, effects_applied={}))


def _archive_replaced_days(state: Any, slot: tuple[int, int], moved: list[dict[str, Any]]) -> None:
    """An orphaned calendar copy would consume the next same-date round's answer."""
    days = getattr(state, "day_history", None)
    if not days:
        return
    index = legacy_position_day_index(*slot)
    live = []
    for position, day in enumerate(days):
        if (
            isinstance(day, dict) and "legacy_week" in day
            and type(day.get("day_index")) is int and day["day_index"] == index
            and weekly_slot(day.get("legacy_week") or 0, day.get("legacy_round") or 0) == slot
        ):
            match = next((i for i, row in enumerate(moved) if _mirrors_original(day, row)), None)
            if match is not None:
                moved.pop(match)
                state.replaced_weekly_records.append({
                    "source": "day_history", "position": position,
                    "record": dict(day, status="superseded"),
                })
                continue
        live.append(day)
    if len(live) != len(days):
        days[:] = live


def archive_weekly_drafts(state: Any, slot: tuple[int, int]) -> None:
    """Only the accepted version belongs in gameplay, prompts and calendar history."""
    # Old calendar saves may predate the binding set during migration.
    # Retain it before moving the competing evidence out of live history.
    binding = weekly_draft_scene_key(state, slot)
    if binding:
        state.scene_versions[f"{slot[0]}:{slot[1]}"] = binding

    for key in _WEEKLY_LISTS:
        records = getattr(state, key)
        live, moved = [], []
        for position, row in enumerate(records):
            if _in_slot(row, slot) and (row.get("status") == "superseded" or not weekly_action_recorded(row)):
                moved.append(row)
                state.replaced_weekly_records.append({
                    "source": key, "position": position, "record": row,
                })
            else:
                live.append(row)
        if moved:
            if key == "round_history":
                _archive_replaced_days(state, slot, moved)
            records[:] = live


def visible_weekly_history(state: Any) -> dict[str, list[Any]]:
    """Only filter the open chapter for readers, summaries and model input.

    Even a damaged menu can have readable prose. Keep the original rows in
    the live state: they also identify replays and bind writes to a save.
    """
    from src.game.pending_weekly_scene import pending_weekly_scene

    event = _get(state, "current_event_data")
    body = event.get("event_description") if isinstance(event, dict) else None
    if not isinstance(body, str) or not body.strip():
        return {}
    slot = weekly_slot(_get(state, "week", 0), _get(state, "current_round", 0))
    if slot is None:
        return {}
    if is_daily_timeline(state):
        timeline = _get(state, "timeline")
        marker = pending_weekly_scene({"timeline": timeline, "scene_versions": _get(state, "scene_versions")})
        if (
            marker is None or marker.physical != slot
            or marker.day_index != timeline.get("day_index")
            or marker.story_date != event.get("story_date")
        ):
            return {}
    visible = {}
    for key in _WEEKLY_LISTS:
        rows = _get(state, key)
        if isinstance(rows, list):
            others = [row for row in rows if not _in_slot(row, slot)]
            if len(others) != len(rows):
                visible[key] = others
    if visible and weekly_history_blocks(state, slot):
        return {}
    return visible


def story_view(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow view without changing the caller's source identity."""
    view = {**snapshot, **visible_weekly_history(snapshot)}
    view.pop("replaced_weekly_records", None)
    view.pop("projected_weekly_slot", None)
    view.pop("projected_weekly_event_id", None)
    return view


@contextmanager
def weekly_replacement_history(state: Any) -> Iterator[None]:
    """Hide the slot being replaced on the authorized, detached draft only.

    The generator must not resume that prose. Restore all three lists before
    publication so the next action still has its original replay evidence.
    """
    slot = state.week, state.current_round
    original = {}
    try:
        for name in _WEEKLY_LISTS:
            rows = getattr(state, name, None)
            if isinstance(rows, list):
                original[name] = rows
                setattr(state, name, [
                    row for row in rows if isinstance(row, dict) and not _in_slot(row, slot)
                ])
        yield
    finally:
        for name, rows in original.items():
            setattr(state, name, rows)

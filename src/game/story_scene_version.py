"""Story identity shared by snapshot publication and illustration lookup."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Optional

from src.game.daily_timeline import is_daily_timeline


def story_text(data: dict[str, Any]) -> str:
    return str(data.get("event_description") or data.get("story_text") or "")


def scene_version_key(data: dict[str, Any], date: Optional[str]) -> str:
    payload = [data.get("event_id"), data.get("revision"), date, story_text(data)]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


def matches_weekly_art(record: dict[str, Any], key: str, versions: dict[str, str]) -> bool:
    """Validate a stored image against the weekly body or a proven menu-only change."""
    if not key or not story_text(record).strip():
        return False
    if key == scene_version_key({"event_description": story_text(record).strip()}, None):
        return True
    current = scene_version_key(record, None)
    if key == current or versions.get("weekly_menu_art") == f"{current}:{key}":
        return True
    # Earlier saves kept the preceding edit key when only options were filled.
    # Rebuild that identity from this exact id AND body, never from the slot alone.
    revision = record.get("revision")
    return (
        type(revision) is int and revision > 1 and bool(record.get("event_id"))
        and key == scene_version_key(dict(record, revision=revision - 1), None)
    )


def retain_weekly_art(
    versions: dict[str, str], slot: str, previous: dict[str, Any], current: dict[str, Any],
    *, issued_menu: bool = False,
) -> None:
    """Keep the edit's identity across repeated menu repairs, never across a text change."""
    key = versions[slot]
    if story_text(previous) != story_text(current):
        # Missing prose can be recovered with the original id and revision.
        restored = dict(previous, event_description=story_text(current))
        if story_text(previous) or scene_version_key(restored, None) != key:
            versions[slot] = scene_version_key(current, None)
            return
        previous = restored
    if previous.get("options") != []:
        return
    if not issued_menu and not (
        previous.get("event_id") and previous.get("event_id") == current.get("event_id")
        and type(previous.get("revision")) is int and type(current.get("revision")) is int
        and current["revision"] == previous["revision"] + 1
    ):
        return
    before, after = scene_version_key(previous, None), scene_version_key(current, None)
    if before != after and matches_weekly_art(previous, key, versions):
        versions["weekly_menu_art"] = f"{after}:{key}"


def weekly_result_key(event_key: str, choice: str, continuation: str) -> str:
    payload = [event_key, choice, continuation]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


def mark_scene_replacement(state: Any) -> None:
    """Persist the change with the story. Untagged pre-upgrade rows stay readable elsewhere."""
    if is_daily_timeline(state):
        index = state.timeline["day_index"]
        week, number = index // 7, index
        date = state.timeline["current_date"]
    else:
        week, number, date = state.week, state.current_round, None
    state.scene_versions[f"{week}:{number}"] = scene_version_key(state.current_event_data, date)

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

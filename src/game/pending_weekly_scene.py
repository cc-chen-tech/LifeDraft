"""Keep the one pending weekly scene in its original storage slot after conversion."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from src.game.daily_timeline import (
    build_daily_timeline,
    is_daily_timeline,
    legacy_position_day_index,
    migrate_legacy_state,
    weekly_slot,
)
from src.game.story_scene_version import scene_version_key, story_text

_MARKER = "pending_weekly"
Slot = tuple[int, int]


def weekly_scene_slot(week: Any, number: Any) -> Optional[Slot]:
    """Keep scene identity exact. Calendar date rounding cannot authorize artwork."""
    if isinstance(week, bool) or isinstance(number, bool):
        return None
    return weekly_slot(week, number)


def remember_pending_scene(state: dict[str, Any]) -> None:
    """Record only the original slot and the projected event's identity, never its prose."""
    slot = weekly_scene_slot(state.get("week", 0), state.get("current_round", 0))
    if slot is None:
        return
    week, number = slot
    event, timeline = state["current_event_data"], state["timeline"]
    if (
        week < 0
        or number not in range(3)
        or not story_text(event)
        or event.get("story_date") != timeline["current_date"]
    ):
        return
    from src.game.weekly_records import weekly_draft_scene_key

    key = scene_version_key(event, timeline["current_date"])
    versions = state.setdefault("scene_versions", {})
    versions[_MARKER] = f"{week}:{number}:{key}"
    binding = weekly_draft_scene_key(state, slot)
    if binding:
        versions[f"{week}:{number}"] = binding


@dataclass(frozen=True)
class PendingWeeklyScene:
    physical: Slot
    day_index: int
    story_date: str
    original_key: str

    @property
    def public(self) -> Slot:
        return self.day_index // 7, self.day_index

    def loaded_from(self, player: Any, saved: dict[str, Any]) -> bool:
        """Only bridge the actual weekly load until the calendar is durably saved."""
        if (
            getattr(player, "_loaded_weekly_slot", None) != self.physical
            or (player.week, player.current_round) != self.physical
            or is_daily_timeline(saved)
            or saved.get("timeline_version") == 2
        ):
            return False
        # Reconstruct only the inputs to the projection, not the entire save history.
        fields = ("week", "current_round", "current_event_data", "character_settings")
        projected = migrate_legacy_state({name: saved[name] for name in fields if name in saved})
        return pending_weekly_scene(projected) == self


def pending_weekly_scene(state: dict[str, Any]) -> Optional[PendingWeeklyScene]:
    marker = (state.get("scene_versions") or {}).get(_MARKER)
    if not isinstance(marker, str) or not is_daily_timeline(state):
        return None
    try:
        week, number, key = marker.split(":")
        slot = int(week), int(number)
        if slot[0] < 0 or slot[1] not in range(3) or len(key) != 64:
            return None
        index = legacy_position_day_index(*slot)
        date = build_daily_timeline(start_date=state["timeline"]["start_date"], day_index=index)
    except (KeyError, ValueError, OverflowError):
        return None
    return PendingWeeklyScene(slot, index, date["current_date"], key)


def lookup_numbers(week: int, number: int) -> tuple[int, ...]:
    """Read both possible slots before the final version check, in the same query."""
    for legacy in range(3):
        if legacy_position_day_index(week, legacy) == number and legacy != number:
            return number, legacy
    return (number,)

"""Recognition context for a settled event whose projection is running late."""

from typing import Any, Mapping, Optional

from src.game.daily_enrichment import (
    applied_receipt,
    enrichment_days,
    matches_story_date,
    projection_matches_history,
    receipt_sources,
    verified_projection_record,
)
from src.game.state import PlayerState
from src.game.world_model_updater import WorldModelUpdater


def _earlier_projection(layer: Any, accepted: dict[int, dict[str, Any]]) -> dict[str, Any]:
    """A repair may see later projections. Only retain records with matching provenance."""
    world = layer.get("world") if isinstance(layer, dict) else None
    if not isinstance(world, dict):
        return {}
    return {
        "world": {
            field: [row for row in records if verified_projection_record(row, accepted)]
            for field, records in world.items()
            if isinstance(records, list)
        }
    }


def projection_history(
    data: Mapping[str, Any], target: Mapping[str, Any]
) -> Optional[Mapping[str, Any]]:
    """Never read a mutable location or landmark description from the latest save."""
    cursor = data["timeline"].get("day_index")
    if type(cursor) is not int or cursor < 0:
        return None
    displayed = target is data.get("current_event_data")
    days = enrichment_days(dict(data))
    if displayed:
        branch = data.get("save_branch")
        if (target.get("save_branch", branch) or "original") != (branch or "original"):
            return None
        shown_day = target.get("day_index", cursor)
        if type(shown_day) is not int or shown_day != cursor:
            return None
        if not matches_story_date(data["timeline"], target, cursor):
            return None
        # A stale display copy can outlive settlement. Other branches and
        # explicitly withdrawn copies cannot supersede the active event.
        if any(
            isinstance(row, dict)
            and row.get("status", "committed") == "committed"
            and (row.get("save_branch", branch) or "original") == (branch or "original")
            and row.get("event_id") == target["event_id"]
            and row.get("revision", 1) == target.get("revision", 1)
            for row in data.get("day_history") or []
        ):
            return None
    elif not any(day is target for day in days):
        return None

    index = cursor if displayed else target["day_index"]
    previous = sorted(
        (day for day in days if day["day_index"] < index),
        key=lambda day: day["day_index"],
    )
    layer = data.get("world_projection_state")
    rejected_rows, accepted = receipt_sources(layer, previous)
    if (
        displayed
        and not rejected_rows
        and len(previous) == len(data.get("day_history") or [])
        and projection_matches_history(layer, accepted, cursor)
    ):
        return data
    projection = _earlier_projection(layer, accepted)
    view = PlayerState()
    landmarks: dict[str, Any] = {}
    for position, day in enumerate(previous):
        if position in rejected_rows:
            continue
        receipt = applied_receipt(day)
        if receipt is None:
            continue
        world = receipt.get("world")
        updates = world.get("location_updates") if isinstance(world, dict) else None
        if isinstance(updates, list):
            view.week = day["day_index"] // 7
            WorldModelUpdater.process_location_updates(view, updates)
        added, entities = receipt.get("entities_materialized"), receipt.get("entities")
        names = added.get("added_landmarks") if isinstance(added, dict) else None
        places = entities.get("landmarks") if isinstance(entities, dict) else None
        if not isinstance(names, list) or not isinstance(places, list):
            continue
        for place in places:
            name = place.get("name") if isinstance(place, dict) else None
            if isinstance(name, str) and name in names and name in (data.get("landmarks") or {}):
                landmarks[name] = {"name": name, "description": place.get("description", "")}
    return {
        "player_name": data.get("player_name"),
        "world_model_data": view.world_model_data,
        "landmarks": landmarks,
        "world_projection_state": projection,
    }

"""Recognize the prior weekly publisher's new-id, revision-one menu repairs."""

from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.ai.models import GameEvent
from src.database.models import Game, GameState
from src.game.daily_timeline import is_daily_timeline
from src.game.pending_weekly_scene import pending_weekly_scene, weekly_scene_slot
from src.game.story_scene_version import matches_weekly_art, scene_version_key, story_text
from src.game.weekly_choices import valid_published_menu


def _complete_menu(event: dict[str, Any], language: str) -> bool:
    """Only a published event can prove the identity of a now-empty menu."""
    try:
        menu = GameEvent.model_validate(event, strict=True)
    except ValueError:
        return False
    return menu.model_dump(exclude_unset=True) == event and valid_published_menu(menu, language)


def recover_weekly_art(db: Session, game_id: int, data: dict[str, Any]) -> dict[str, Any]:
    """Prove an old menu-only handoff on read, without writing to the save."""
    versions = data.get("scene_versions")
    if not isinstance(versions, dict) or not versions:
        return data
    current = data.get("current_event_data")
    pending = pending_weekly_scene(data)
    slot: Optional[tuple[int, int]]
    if is_daily_timeline(data):
        if not pending:
            return data
        slot = pending.physical
        if data["timeline"].get("day_index") != pending.day_index:
            history = data.get("day_history")
            if not isinstance(history, list):
                return data
            current = next((
                row for row in reversed(history)
                if isinstance(row, dict) and row.get("day_index") == pending.day_index
            ), None)
        if (
            not isinstance(current, dict) or current.get("story_date") != pending.story_date
            or scene_version_key(current, pending.story_date) != pending.original_key
        ):
            return data
    else:
        slot = weekly_scene_slot(data.get("week", 0), data.get("current_round", 0))
    if slot is None or not isinstance(current, dict):
        return data

    position = f"{slot[0]}:{slot[1]}"
    version = versions.get(position)
    if (
        not isinstance(version, str) or len(version) != 64
        or type(current.get("revision")) is not int or current["revision"] != 1
        or not current.get("event_id") or not story_text(current)
        or not isinstance(current.get("options"), list)
        or matches_weekly_art(current, version, versions)
    ):
        return data

    # Only this ambiguous legacy case reads prior events. Never fetch full
    # stories from other games or unrelated fields such as the player's history.
    col = GameState.state_json
    query = select(
        col["current_event_data"], col["week"], col["current_round"],
        col["save_branch"].as_string(), col["scene_versions"][position].as_string(),
        col["resume_view"]["phase"].as_string(), col["timeline"]["version"].as_integer(),
        col["scene_versions"]["pending_weekly"].as_string(),
        col["resume_view"].as_string().is_not(None), Game.language,
    ).join(Game, Game.game_id == GameState.game_id).where(
        GameState.game_id == game_id
    ).order_by(GameState.state_id.desc())

    active_id = current["event_id"]
    cleared = not current["options"]
    # Projection can fill a formerly blank weekly date.
    date = current.get("story_date", "")
    source_dates = (date, "") if pending else (date,)
    traversed: set[str] = set()
    seen = published = False
    with db.execute(query.execution_options(yield_per=8)) as rows:
        for event, week, number, branch, key, phase, timeline, marker, resuming, language in rows:
            if branch != data.get("save_branch") or key != version:
                break
            if timeline == 2 and pending and not seen and marker == versions.get("pending_weekly"):
                continue
            if (
                timeline == 2 or weekly_scene_slot(week, number) != slot
                or not isinstance(event, dict) or not event.get("event_id")
                or type(event.get("revision")) is not int or event["revision"] < 1
                or story_text(event) != story_text(current)
            ):
                break
            if cleared and (
                not isinstance(event["event_id"], str) or not event["event_id"].strip()
                or event.get("story_date", "") not in source_dates
            ):
                break
            seen = True
            if event["event_id"] == active_id:
                if event["revision"] != 1:
                    break
                if published or event.get("options") == []:
                    continue
                if not cleared:
                    published = bool(event.get("options"))
                elif not resuming:
                    # Generation and failure snapshots can still carry
                    # options. Only the publisher clears resume_view.
                    if not _complete_menu(event, language):
                        break
                    published = True
                continue
            if not published or event.get("options") != [] or phase != "generating":
                break
            if cleared:
                # An earlier revision of an ID already visited is a
                # rollback, even across multiple new-ID menu handoffs.
                traversed.add(active_id)
                if event["event_id"] in traversed:
                    break
            if scene_version_key(event, None) == version:
                proof = f"{scene_version_key(current, None)}:{version}"
                return dict(data, scene_versions=dict(versions, weekly_menu_art=proof))
            if event["revision"] != 1:
                break
            active_id, published = event["event_id"], False
    return data

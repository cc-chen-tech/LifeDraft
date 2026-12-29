"""Publish collection entries without saving the chapter held by a stale game loop."""

import logging
from contextlib import contextmanager
from copy import copy, deepcopy
from datetime import datetime, timezone
from itertools import islice
from threading import Lock
from typing import Any, Iterator, Optional

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.api.session_store import GameLoopSession
from src.database.collection_snapshot import new_game_state
from src.database.models import Game, GameState, SessionLocal
from src.database.state_repository import StateRepository, with_saved_profile
from src.game.state import PlayerState
from src.services.entity_recognition_service import item_description_contexts
from src.services.image.collection_keys import detach_collection_images
from src.utils.legacy_data import strip_retired_wealth_keys

logger = logging.getLogger(__name__)
_Key = tuple[str, str]
_Stamp = tuple[int, Optional[datetime]]
_pending: dict[tuple[int, str, str], bool] = {}
_lock = Lock()


def _conflict() -> HTTPException:
    return HTTPException(409, "收集条目或存档已变化，请重新读取存档")


@contextmanager
def _reserve(game_id: int, keys: set[_Key], generating: bool, creating: bool) -> Iterator[None]:
    # The synchronous worker owns its slot even if the ASGI caller disconnects.
    slots = {(game_id, field, name) for field, name in keys}
    with _lock:
        # A reader is allowed to delete and recreate a record while a description
        # is in flight. The old worker must then fail its object identity check.
        if any(generating or _pending[slot] for slot in slots.intersection(_pending)):
            raise HTTPException(409, "该条目正在生成中，请稍后重试")
        if generating:
            _pending.update(dict.fromkeys(slots, creating))
    try:
        yield
    finally:
        if generating:
            with _lock:
                for slot in slots:
                    _pending.pop(slot, None)


def _head(
    db: Session, game_id: int, user_id: Optional[int], branch: Optional[str], *, lock: bool
) -> tuple[Game, dict[str, Any], _Stamp]:
    game = (
        StateRepository._lock_game_for_projection_merge(db, game_id)
        if lock
        else db.get(Game, game_id)
    )
    if game is None or game.user_id != user_id:
        raise _conflict()
    row = (
        db.query(GameState.state_json, GameState.state_id, GameState.created_at)
        .filter_by(game_id=game_id)
        .order_by(GameState.state_id.desc())
        .first()
    )
    saved = row[0] if row is not None else game.initial_state
    if not isinstance(saved, dict) or saved.get("save_branch") != branch:
        raise _conflict()
    return game, saved, (row[1], row[2]) if row is not None else (0, None)


def _check_target_history(
    db: Session,
    game_id: int,
    origin: _Stamp,
    head: _Stamp,
    before: dict[_Key, Any],
    excluded: set[_Key],
) -> None:
    if origin == head:
        return
    # Another process can delete and re-add an identical entry. Check the
    # intervening collection slices without loading any story text or holding
    # a connection during the model call. A pruned origin cannot prove identity.
    for (field, name), entry in before.items():
        found_origin = origin[0] == 0
        auto_origin = False
        new_auto_saves = 0
        rows = db.query(
            GameState.state_id,
            GameState.created_at,
            GameState.is_save_point,
            GameState.state_json[field],
            GameState.state_json["collection_exclusions"][field],
        ).filter(
            GameState.game_id == game_id,
            GameState.state_id >= origin[0],
            GameState.state_id <= head[0],
        )
        for state_id, created_at, manual, entries, hidden in rows.yield_per(8):
            if (state_id, created_at) == origin:
                found_origin = True
                auto_origin = not manual
            elif not manual:
                new_auto_saves += 1
            if (
                (name in (entries or {})) != (entry is not None)
                or (name in (hidden or [])) != ((field, name) in excluded)
            ):
                raise _conflict()
        # A manual save survives pruning even when every intervening deletion
        # has rolled out of the automatic snapshot window.
        keep = StateRepository.AUTO_SNAPSHOT_KEEP_COUNT
        if not found_origin or (not auto_origin and 0 < keep <= new_auto_saves):
            raise _conflict()


def _excluded(data: dict[str, list[str]], keys: set[_Key]) -> set[_Key]:
    return {(field, name) for field, name in keys if name in data.get(field, [])}


def entry_still_deleted(
    db: Session, game: int, user: int, branch: Optional[str], field: str, name: str
) -> bool:
    """A same-name replacement after the state commit owns the current pictures."""
    _, saved, _ = _head(db, game, user, branch, lock=True)
    return name not in saved.get(field, {})


def _merge_exclusions(
    original: dict[str, list[str]], changes: dict[_Key, Any]
) -> dict[str, list[str]]:
    """Merge only affected names. Automatic recognition must respect deletions."""
    result = dict(original)
    for field in {f for f, _ in changes} - {"relationships"}:
        excluded = set(result.get(field, []))
        for (group, name), value in changes.items():
            if field == group:
                if value is None:
                    excluded.add(name)
                else:
                    excluded.discard(name)
        if excluded:
            result[field] = sorted(excluded)
        else:
            result.pop(field, None)
    return result


def _apply(target: dict[str, Any], name: str, value: Any) -> None:
    if value is None:
        target.pop(name, None)
    else:
        target[name] = value


def _fragments(item: str, history: Any, limit: int) -> list[str]:
    if not isinstance(history, list):
        raise _conflict()
    try:
        return item_description_contexts(item, islice(history, limit))
    except (AttributeError, TypeError) as exc:
        raise _conflict() from exc


@contextmanager
def collection_edit(
    game_id: int,
    session: GameLoopSession,
    player: PlayerState,
    keys: set[_Key],
    *,
    creating: bool = False,
    generating: bool = True,
) -> Iterator[PlayerState]:
    """Take a private copy, wait for the SDK without a DB connection, then compare and merge."""
    loop, user, branch = session.game_loop, session.user_id, player.save_branch

    prompt: Optional[tuple[str, int, list[str]]] = None
    with loop._daily_mutation_lock:
        references = {(f, k): getattr(player, f).get(k) for f, k in keys}
        before = deepcopy(references)
        excluded = _excluded(player.collection_exclusions, keys)
        draft = copy(player)
        draft.collection_exclusions = deepcopy(player.collection_exclusions)
        fields = {f for f, _ in keys}
        if "characters" in fields:
            draft.character_settings = deepcopy(player.character_settings)
        for field in fields:
            setattr(draft, field, dict(getattr(player, field)))
        for (field, name), entry in before.items():
            if entry is not None:
                getattr(draft, field)[name] = deepcopy(entry)
        if creating and generating:
            draft.round_history = deepcopy(player.round_history)
            item = next(name for field, name in keys if field == "items")
            limit = len(draft.round_history)
            prompt = item, limit, _fragments(item, draft.round_history, limit)

    def check_history(history: Any) -> None:
        # Later chapters may mention the same item. Only re-read the original
        # history window and compare the fragments actually sent to the model.
        if prompt is not None:
            item, limit, expected = prompt
            if _fragments(item, history, limit) != expected:
                raise _conflict()

    def check_live() -> None:
        check_history(player.round_history)
        if (
            session.retired
            or session.preview is not None
            or session.game_loop is not loop
            or session.game_id != game_id
            or session.user_id != user
            or loop.get_state() is not player
            or player.save_branch != branch
            or (dated and player.week != draft.week)
            or (
                "characters" in fields
                and (player.player_name, player.character_settings)
                != (draft.player_name, draft.character_settings)
            )
            or _excluded(player.collection_exclusions, keys) != excluded
            or any(
                getattr(player, f).get(k) is not entry or entry != before[f, k]
                for (f, k), entry in references.items()
            )
        ):
            raise _conflict()

    def check_saved(saved: dict[str, Any], game: Game) -> None:
        check_history(saved.get("round_history", []))
        if dated and saved.get("week", 0) != draft.week:
            raise _conflict()
        if "characters" in fields:
            settings = saved.get("character_settings", {})
            if (
                with_saved_profile(saved, game.initial_state).get("player_name", "") != draft.player_name
                or not isinstance(settings, dict)
                or PlayerState.normalize_legacy_cast(strip_retired_wealth_keys(settings))
                != draft.character_settings
            ):
                raise _conflict()
        if _excluded(saved.get("collection_exclusions", {}), keys) != excluded:
            raise _conflict()
        for (field, name), old in before.items():
            current = saved.get(field, {}).get(name)
            if current != old and not (
                field == "relationships" and current is None and name in revived
            ):
                raise _conflict()

    dated = creating
    revived: set[str] = set()
    with _reserve(game_id, keys, generating, creating):
        if generating:
            check_live()
            with SessionLocal() as db:
                source_game, source, origin = _head(db, game_id, user, branch, lock=False)
                check_saved(source, source_game)
            del source, source_game
        yield draft
        changes = {
            (f, k): getattr(draft, f).get(k)
            for f, k in keys
            if getattr(draft, f).get(k) != before[f, k]
        }
        # A later choice can set an affinity before the reader restores a
        # deleted NPC. Carry that score with the NPC, never over a different saved score.
        for (field, name), value in list(changes.items()):
            if (
                value is not None
                and field in ("items", "landmarks")
                and before[field, name] is None
            ):
                dated = True
            if field == "characters" and value is not None and (field, name) in excluded:
                revived.add(name)
                changes["relationships", name] = draft.relationships[name]
        try:
            with loop._daily_mutation_lock, SessionLocal() as db:
                game, saved, head = _head(db, game_id, user, branch, lock=True)
                check_live()
                check_saved(saved, game)
                if not changes:
                    return
                if generating:
                    _check_target_history(db, game_id, origin, head, before, excluded)
                payload = dict(saved)
                for field in {f for f, _ in changes}:
                    payload[field] = dict(saved.get(field, {}))
                for (field, name), value in changes.items():
                    _apply(payload[field], name, value)
                    if value is None and field in ("characters", "items", "landmarks"):
                        detach_collection_images(db, game_id, field[:-1], name)
                exclusions = _merge_exclusions(saved.get("collection_exclusions", {}), changes)
                if exclusions:
                    payload["collection_exclusions"] = exclusions
                else:
                    payload.pop("collection_exclusions", None)
                db.add(
                    new_game_state(
                        db, game_id=game_id,
                        week=payload.get("week", 0),
                        age=payload.get("age", player.age),
                        state_json=payload,
                    )
                )
                game.updated_at = datetime.now(timezone.utc)  # type: ignore[assignment]
                db.flush()
                with session.commit_lock:
                    check_live()
                    db.commit()
                    for (field, name), value in changes.items():
                        _apply(getattr(player, field), name, value)
                    player.collection_exclusions = _merge_exclusions(
                        player.collection_exclusions, changes
                    )
        except SQLAlchemyError as exc:
            logger.warning("Collection save failed: %s", type(exc).__name__)
            raise HTTPException(500, "收集变更未能保存，已恢复原状态，请重试") from exc
        try:
            with SessionLocal() as db:
                StateRepository()._prune_old_auto_snapshots(db, game_id)
        except SQLAlchemyError as exc:
            logger.warning("Collection snapshot cleanup failed: %s", type(exc).__name__)

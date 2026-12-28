"""Read an owned save point privately, then confirm the selected branch exactly once."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from secrets import token_hex
from typing import Optional, Union

from fastapi import HTTPException
from sqlalchemy.orm import Session

from src.api.services.daily_worker_save import (
    _mark_orphaned_generation_interrupted,
    bind_daily_worker,
    recover_interrupted_generation,
)
from src.api.services.generation_snapshot import _same_chapter, _saved_state
from src.api.services.regeneration_receipts import supersede_receipt
from src.api.session_store import GameLoopSession, session_store
from src.database.db import GameDatabase
from src.database.models import Game, SceneImage, User
from src.database.save_point_repository import (
    SavePointRepository,
    SavePointSource,
    snapshot_digest,
)
from src.database.singletons import get_game_db
from src.database.state_repository import StaleGameState
from src.game.game_loop import GameLoop
from src.game.state import PlayerState
from src.services.daily_recommended_prefetch_repository import (
    DailyRecommendedPrefetchRepository,
)
from src.services.image.scene_source import (
    saved_scene_state,
    scene_history,
    scene_source,
)
from src.utils.language import detect_language_from_state

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SavePointPreview:
    source: SavePointSource
    etag: str
    digest: str


def _view_digest(loop: GameLoop) -> str:
    return snapshot_digest(
        {
            "state": loop.player_state.to_dict() if loop.player_state else None,
            "event": loop.current_event.model_dump() if loop.current_event else None,
        }
    )


def open_preview(state_id: int, user_id: int) -> GameLoopSession:
    from src.api.routers.gameplay.sse_helpers import _get_game_state_lock

    selected = SavePointRepository().select_save_point(state_id, user_id)
    if selected is None:
        raise HTTPException(status_code=404, detail="Save point not found or not owned by user")
    source, data = selected
    language = detect_language_from_state(data)
    loop = GameLoop(language=language, quality_level=data.get("constraint_level", "expert"))
    try:
        loop.load_game(data, resume_workers=False)
        _mark_orphaned_generation_interrupted(loop)
        preview = SavePointPreview(source, f'"{token_hex(16)}"', _view_digest(loop))
        with _get_game_state_lock(source.game_id):
            return session_store.put(
                source.game_id, loop, user_id=user_id, language=language, preview=preview
            )
    except Exception:
        loop.shutdown()
        raise


async def resume_committed_session(session: Optional[GameLoopSession]) -> Optional[GameLoopSession]:
    """Continue and polling in a normal tab must never adopt an API-only preview."""
    preview = getattr(session, "preview", None)
    if session is None or not isinstance(preview, SavePointPreview):
        return session
    from src.api.routers.gameplay.sse_helpers import _get_game_state_lock

    game_id, user_id = preview.source.game_id, preview.source.user_id
    if session.game_id != game_id or session.user_id != user_id:
        raise HTTPException(status_code=409, detail="stale_save_point_preview")

    def resume() -> Optional[GameLoopSession]:
        with _get_game_state_lock(game_id):
            current = session_store.get(game_id, user_id)
            if current is None or current.preview is None:
                return current
            data = get_game_db().load_saved_game(game_id, user_id)
            if data is None:
                raise HTTPException(status_code=404, detail="Game not found")
            language = detect_language_from_state(data)
            loop = GameLoop(language=language, quality_level=data.get("constraint_level", "expert"))
            try:
                bind_daily_worker(loop, game_id)
                loop.load_game(data)
                recover_interrupted_generation(loop, game_id)
                return session_store.put(game_id, loop, user_id=user_id, language=language)
            except Exception:
                loop.shutdown()
                raise

    return await asyncio.to_thread(resume)


def _isolate_unversioned_scenes(db: Session, game_id: int, candidate: PlayerState) -> None:
    """Keep matching keyed media and shared history. Never infer a changed legacy image's source."""
    previous = saved_scene_state(db, game_id)
    current = candidate.to_dict()
    before, after = scene_history(previous), scene_history(current)
    for image in (
        db.query(SceneImage)
        .filter(SceneImage.game_id == game_id, SceneImage.source_key.is_(None))
        .with_for_update()
    ):
        slot = int(image.week), int(image.round_number)
        stage = str(image.stage)
        original = scene_source(previous, *slot, before).for_stage(stage)
        selected = scene_source(current, *slot, after).for_stage(stage)
        if original == selected or (
            selected.migrated_from(original) and original.includes(image) and selected.includes(image)
        ):
            continue
        # A non-digest tag cannot match any future event, even when the
        # rewound branch later reaches a slot without a saved story today.
        setattr(image, "source_key", f"unattributed-{image.scene_id}")


def confirm_preview(database: GameDatabase, game_id: int, user_id: int, etag: str) -> bool:
    from src.api.routers.gameplay.sse_helpers import _get_game_state_lock

    with _get_game_state_lock(game_id):
        session = session_store.get(game_id, user_id)
        preview = session.preview if session else None
        if (
            session is None
            or preview is None
            or preview.etag != etag
            or preview.source.game_id != game_id
            or preview.source.user_id != user_id
        ):
            raise HTTPException(status_code=409, detail="stale_save_point_preview")
        loop = session.game_loop
        with loop._daily_mutation_lock:
            if loop.player_state is None or loop.game_id != game_id:
                raise HTTPException(status_code=409, detail="stale_save_point_preview")
            candidate = loop.player_state.model_copy(deep=True)
            # A save point restores the prose, not the previous branch's request identity.
            candidate.last_story_rewrite = None
            # The transaction verifies the source even for an automatic snapshot.
            # Never persist a one-shot marker if projection settings changed.
            candidate.world_projection_state.pop("rewind_from_state_id", None)

            def guard(db: Session) -> bool:
                if (
                    session.retired
                    or session.preview is not preview
                    or _view_digest(loop) != preview.digest
                ):
                    return False
                # The Continue button must never follow an unconfirmed or rolled-back preview.
                owner = db.get(User, user_id)
                if owner is None:
                    return False
                setattr(owner, "last_active_game_id", game_id)
                _isolate_unversioned_scenes(db, game_id, candidate)
                DailyRecommendedPrefetchRepository(db).invalidate_game(game_id)
                supersede_receipt(db, game_id)
                return True

            try:
                if not database.save_game_progress(
                    game_id, candidate, restore=preview.source, snapshot_guard=guard
                ):
                    return False
            except StaleGameState as exc:
                raise HTTPException(status_code=409, detail="stale_save_point_preview") from exc
            loop.player_state = candidate
            bind_daily_worker(loop, game_id)
            session.preview = None
        try:
            loop.resume_daily_workers({"_game_id": game_id})
        except Exception as exc:
            logger.warning(
                "Restored workers deferred game_id=%s error_type=%s", game_id, type(exc).__name__
            )
        return True


def save_current_snapshot(
    database: GameDatabase,
    session: GameLoopSession,
    game_id: int,
    user_id: int,
    *,
    manual: bool = False,
    save_name: Optional[str] = None,
) -> Optional[Union[bool, int]]:
    """An ordinary button press must never turn a detached session into a rewind."""
    from src.api.routers.gameplay.sse_helpers import _get_game_state_lock

    loop = session.game_loop
    with _get_game_state_lock(game_id), loop._daily_mutation_lock:
        state = loop.get_state()
        if state is None:
            raise HTTPException(status_code=400, detail="No game state to save")
        candidate = state.model_copy(deep=True)

        def guard(db: Session) -> bool:
            game = db.get(Game, game_id)
            if (
                game is None
                or game.user_id != user_id
                or session.retired
                or session.preview
                or session.game_loop is not loop
                or loop.game_id != game_id
            ):
                return False
            latest = _saved_state(db, game_id)
            if not _same_chapter(candidate, latest):
                return False
            # A manual snapshot of an already persisted chapter must also
            # preserve any enrichment completed by a different session.
            for field in type(candidate).model_fields:
                setattr(candidate, field, getattr(latest, field))
            return True

        try:
            if manual:
                return database.create_save_point(
                    game_id, user_id, candidate, save_name, snapshot_guard=guard
                )
            return database.save_game_progress(game_id, candidate, snapshot_guard=guard)
        except StaleGameState as exc:
            raise HTTPException(status_code=409, detail="stale_game_snapshot") from exc

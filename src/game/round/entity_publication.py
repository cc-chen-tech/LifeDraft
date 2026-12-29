"""Bind optional scene backfills to their source, never just to a name."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence

from sqlalchemy.orm import Session

from src.database.collection_snapshot import record_publication
from src.database.models import CollectionImageJob, Game, Image
from src.services.image.collection_keys import image_role, visible_card_images
from src.services.image.ownership import StoredImage, lock_image_game
from src.services.image.scene_source import SceneSource, SceneVersionConflict, saved_scene_state, scene_source
from src.services.image_service import ImageService
from src.services.portrait_selection import scene_reference_scope


def _owner(db: Session, game_id: int) -> tuple[Any, ...]:
    row = db.query(Game.user_id, Game.created_at).filter_by(game_id=game_id).first()
    if row is None:
        raise SceneVersionConflict()
    return tuple(row)


@dataclass(frozen=True)
class EntityOrigin:
    game_id: int
    owner: tuple[Any, ...]
    week: int
    number: int
    stage: str
    source: SceneSource
    branch: Optional[str]
    scope: str

    @classmethod
    def capture(
        cls, db: Session, game_id: int, week: int, number: int, stage: str,
        state: dict[str, Any], source: SceneSource, expected_branch: Optional[str], profile: dict[str, Any],
    ) -> EntityOrigin:
        from src.services.collection_image_jobs import _story_scope

        branch = state.get("save_branch")
        scope = _story_scope(branch, state.get("character_settings"))
        if expected_branch is not None and (
            (branch or "original") != expected_branch or scope != _story_scope(branch, profile)
        ):
            raise SceneVersionConflict()
        return cls(game_id, _owner(db, game_id), week, number, stage, source.for_stage(stage), branch, scope)

    def check(
        self, db: Session, published: Sequence[tuple[str, StoredImage]] = (),
    ) -> dict[str, Any]:
        from src.services.collection_image_jobs import _story_scope

        state = saved_scene_state(db, self.game_id)
        if (
            _owner(db, self.game_id) != self.owner
            or _story_scope(state.get("save_branch"), state.get("character_settings")) != self.scope
            or scene_source(state, self.week, self.number).for_stage(self.stage) != self.source
        ):
            raise SceneVersionConflict()
        for name, asset in published:
            self._require_visible(db, name, asset)
        return state

    def _require_visible(self, db: Session, name: str, asset: StoredImage) -> None:
        from src.services.collection_image_jobs import saved_player_name

        if asset.image_type == "location":
            current = asset.reload(db)
            if current is None or not current.is_active or current.entity_name != name:
                raise SceneVersionConflict()
            return
        # A retained older row can still be active. Only the card actually
        # shown in this branch may be used to finish the scene.
        winner = next(visible_card_images(
            db, self.game_id, player_name=saved_player_name(db, self.game_id), image_type=asset.image_type,
            entity_name=name, scope=scene_reference_scope(db, self.game_id),
        ), None)
        if winner is None or StoredImage.capture(winner[2]) != asset:
            raise SceneVersionConflict()

    def missing(self, db: Session, kind: str, name: str, state: dict[str, Any]) -> bool:
        from src.services.collection_image_jobs import saved_player_name

        if not self.source.story_text or not name or kind not in ("item", "character", "location"):
            return False
        if kind != "location":
            if name in (state.get("collection_exclusions") or {}).get(kind + "s", []):
                return False
            if kind == "character" and name == saved_player_name(db, self.game_id):
                return False
            scope = scene_reference_scope(db, self.game_id)
            if scope is not None and not scope.knows(kind, name):
                return False
            pending = db.query(CollectionImageJob.job_id).filter_by(
                game_id=self.game_id, entity_type=kind, name=name
            ).filter(CollectionImageJob.active_key.isnot(None)).first()
            if pending is not None:
                return False
        # Delayed workers must not overwrite either a manual choice or another
        # completed backfill. A gallery location is not a collection landmark.
        return db.query(Image.image_id).filter(
            Image.game_id == self.game_id, image_role(kind), Image.entity_name == name,
            Image.is_active.is_(True),
        ).first() is None

    def publish(
        self, db: Session, service: ImageService, asset: StoredImage, kind: str, name: str,
        entry: Any, valid: Optional[Callable[[], bool]],
    ) -> StoredImage:
        db.rollback()
        try:
            if (valid is not None and not valid()) or not lock_image_game(db, self.game_id):
                raise SceneVersionConflict()
            state = self.check(db)
            candidate = asset.reload(db, for_update=True)
            key = "npc" if kind == "character" else kind
            if (
                candidate is None or candidate.is_active or asset.game_id != self.game_id
                or asset.image_type != kind or candidate.entity_name != name
                or asset.entity_key != f"{key}_{name}"
                or (state.get(kind + "s") or {}).get(name) != entry
                or not self.missing(db, kind, name, state)
            ):
                raise SceneVersionConflict()
            if kind != "location":
                record_publication(candidate, self.branch)
            candidate.is_active = True
            db.flush()
            self._require_visible(db, name, asset)
            db.commit()
            return asset
        except Exception:
            db.rollback()
            lock_image_game(db, self.game_id)
            candidate = asset.reload(db, for_update=True)
            if candidate is not None and not candidate.is_active:
                db.delete(candidate)
            db.commit()
            service.delete_image_files([asset])
            raise

"""State repository for game state persistence."""

import logging
import os
from copy import deepcopy
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, ContextManager, Dict, NamedTuple, Optional
from uuid import uuid4

from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session

from src.database.game_repository import (
    current_chapter_length, game_chapter_length, saved_story_settings,
)
from src.database.collection_snapshot import branch_visibility, keeps_collection_access, new_game_state
from src.database.models import (
    CollectionImageJob,
    DailyWorldProjection,
    Game,
    GameState,
    Image,
    PortraitImageGenerationJob,
    SessionLocal,
    get_db,
)
from src.game.story_edit import StoryEditConflict, require_source_snapshot
from src.game.story_scene_version import mark_scene_replacement
from src.game.story_origin import (
    StoryOriginLocked,
    StoryOriginRevisionConflict,
    story_origin_is_locked,
)

if TYPE_CHECKING:
    from src.ai.models import GameEvent
    from src.database.save_point_repository import SavePointSource
    from src.game.state import PlayerState

from src.observability.diagnostics import emit_diagnostic

logger = logging.getLogger(__name__)


class StaleGameState(ValueError):
    """Another transaction replaced the source or fenced the candidate."""


def with_saved_profile(data: Dict[str, Any], initial: Any) -> Dict[str, Any]:
    """Older snapshots can omit profile fields retained by the game's initial save."""
    if not isinstance(initial, dict):
        return data
    missing = {
        key: initial[key]
        for key in ("player_name", "life_vision")
        if not data.get(key) and initial.get(key)
    }
    return {**data, **missing} if missing else data


def _snapshot_chapter_length(
    db: Session, game_id: int, data: Dict[str, Any]
) -> Dict[str, Any]:
    """A settings PATCH can be newer than the most recent story snapshot."""
    if current_chapter_length(db, game_id) == "listen":
        return {**data, "daily_chapter_length": "listen"}
    if "daily_chapter_length" in data:
        data = dict(data)
        data.pop("daily_chapter_length")
    return data


def snapshot_profile(
    db: Session, game_id: int, data: Dict[str, Any]
) -> Dict[str, Any]:
    """Resolve legacy fields inside the transaction that selected the snapshot."""
    data = _snapshot_chapter_length(db, game_id, data)
    if data.get("player_name") and data.get("life_vision"):
        return data
    initial = db.query(Game.initial_state).filter_by(game_id=game_id).scalar()
    return with_saved_profile(data, initial)


def gameplay_snapshot(db: Session, game_id: int, data: Dict[str, Any]) -> Dict[str, Any]:
    """Rebuild the same read-only evidence for locked saves and choice commits."""
    from src.database.weekly_scene_history import recover_weekly_art

    return recover_weekly_art(db, game_id, snapshot_profile(db, game_id, data))


def latest_snapshot_branch(db: Session, game_id: int) -> Optional[str]:
    """Distinguish a legacy snapshot from a save with no snapshots yet."""
    # SQLite may evaluate JSON_EXTRACT on older rows before ORDER BY ... LIMIT.
    # Select the latest key first so only one potentially large story is parsed.
    head = select(func.max(GameState.state_id)).where(GameState.game_id == game_id).scalar_subquery()
    row = (
        db.query(GameState.state_json["save_branch"].as_string())
        .filter(GameState.state_id == head)
        .first()
    )
    return (row[0] or "original") if row is not None else None


class ProfileRevision(NamedTuple):
    """The state used to prepare a profile edit. Kept out of player data."""

    owner: Optional[int]
    snapshot: Optional[int]
    created: Optional[datetime]
    settings: Dict[str, str]

    @classmethod
    def capture(cls, game: Game, state: Optional[GameState]) -> "ProfileRevision":
        return cls(
            game.user_id, state.state_id if state else None, state.created_at if state else None,
            saved_story_settings(game),
        )


class StateRepository:
    """Repository for game state read/write operations."""

    # P3-存储优化：自动快照保留上限。
    # 时间线（get_all_states_for_game）展示最近 50 个快照，保留最近 30 个
    # 自动快照既维持时间线体验，又阻止 game_states 无界膨胀
    # （此前每局数百行 × 单行数百KB~3.4MB）。手动存档点永不删除。
    AUTO_SNAPSHOT_KEEP_COUNT: int = int(
        os.getenv("GAME_STATE_AUTO_SNAPSHOT_KEEP", "30")
    )

    @staticmethod
    def require_save_branch(
        db: Session, game_id: int, player_state: "PlayerState"
    ) -> Optional[GameState]:
        """Compare under the game writer lock before copying or merging any saved state."""
        latest = (
            db.query(GameState).filter(GameState.game_id == game_id)
            .order_by(GameState.state_id.desc()).first()
        )
        data = latest.state_json if latest is not None else None
        branch = data.get("save_branch") if isinstance(data, dict) else None
        if branch != player_state.save_branch:
            raise StaleGameState("stale_save_branch")
        if player_state.current_event_data:
            from src.game.weekly_choices import conflicting_weekly_menu

            if latest is None:
                game = db.get(Game, game_id)
                data = game.initial_state if game is not None else None
            if conflicting_weekly_menu(data, player_state):
                raise StaleGameState("stale_event_revision")
        return latest

    def save_state(self, game_id: int, player_state: "PlayerState") -> None:
        """
        Save a game state snapshot.

        Args:
            game_id: Game ID
            player_state: Current player state
        """
        with get_db() as db:
            game = self._lock_game_for_projection_merge(db, game_id)
            self.require_save_branch(db, game_id, player_state)
            if game is not None:
                player_state.daily_chapter_length = game_chapter_length(game)
            state = new_game_state(
                db, game_id=game_id,
                week=player_state.week,
                age=player_state.age,
                state_json=player_state.to_dict(),
            )
            db.add(state)
            db.commit()

    def load_game_state(self, game_id: int) -> Optional[Dict[str, Any]]:
        """
        Load the latest game state.

        Args:
            game_id: Game ID

        Returns:
            Latest state dictionary or None
        """
        with get_db() as db:
            # First try to get the latest snapshot from GameState
            state = (
                db.query(GameState)
                .filter(GameState.game_id == game_id)
                .order_by(GameState.state_id.desc())
                .first()
            )

            if state is not None:
                if not isinstance(state.state_json, dict):
                    return None
                return _snapshot_chapter_length(db, game_id, state.state_json)

            # If no snapshots found, fallback to the initial state in the Game record
            game = db.query(Game).filter(Game.game_id == game_id).first()
            if game and isinstance(game.initial_state, dict):
                return _snapshot_chapter_length(db, game_id, game.initial_state)

            return None

    def save_game_progress(
        self,
        game_id: int,
        player_state: "PlayerState",
        *,
        expected_event: Optional["GameEvent"] = None,
        expected_profile: Optional[ProfileRevision] = None,
        expected_state_id: Optional[int] = None,
        snapshot_guard: Optional[Callable[[Session], bool]] = None,
        commit_guard: Optional[ContextManager[None]] = None,
        preserve_collection_access: bool = False,
        restore: Optional["SavePointSource"] = None,
    ) -> bool:
        """
        保存游戏进度（更新最新状态）。

        Args:
            game_id: 游戏ID
            player_state: 当前玩家状态
            expected_state_id: 若指定，仅当最新存档版本仍一致时保存。

        Returns:
            是否成功
        """
        if not player_state:
            logger.error(
                f"save_game_progress: player_state is None for game_id={game_id}"
            )
            return False

        # ★ 显示用周数（人类可读，从1开始）
        week_display = (
            f"第{player_state.week + 1}周"
            if player_state.week is not None
            else "未知周"
        )
        logger.info(
            f"save_game_progress: Saving game_id={game_id}, {week_display}, age={player_state.age}"
        )

        # ★ Bug #29/#16 修复：不再清除 current_event_data。
        # current_event_data 保存玩家当前看到的事件，即使该轮已在 round_history 中，
        # 它也是正常状态（下一事件可能尚未生成）。清除它会导致刷新后章节重新生成。
        db = SessionLocal()
        try:
            verified_images: dict[str, bytes] = {}
            confirmed = restore if snapshot_guard is not None else None
            if confirmed is not None and confirmed.images:
                from src.database.collection_restore import check_restore_images

                verified_images = check_restore_images(confirmed)
            game = self._lock_game_for_projection_merge(db, game_id)
            if restore is not None:
                expected_state_id = restore.head_id
            merge_projection = self._projection_merge_enabled(player_state)
            if expected_state_id is not None:
                # Check inside the write transaction so a detached worker
                # cannot publish after a different loop has saved a new day.
                latest_id = (
                    db.query(GameState.state_id)
                    .filter(GameState.game_id == game_id)
                    .order_by(GameState.state_id.desc())
                    .limit(1)
                    .scalar()
                )
                if game is None or latest_id != expected_state_id:
                    raise StaleGameState("stale_event_revision")
            if restore is not None and (
                game is None
                or restore.game_id != game_id
                or game.user_id != restore.user_id
                or not restore.matches(db, game)
            ):
                raise StaleGameState("stale_restore_source")
            latest = self.require_save_branch(db, game_id, player_state) if restore is None else None
            if expected_profile is not None and (
                game is None or ProfileRevision.capture(game, latest) != expected_profile
            ):
                raise StaleGameState("stale_character_settings")
            if expected_event is not None:
                if game is None:
                    raise StoryEditConflict("stale_story_edit")
                snapshot = latest.state_json if latest else game.initial_state
                require_source_snapshot(expected_event, snapshot, player_state)
                # A manual edit owns only the event and its receipt. Another
                # session may have finished enrichment during model inference.
                if isinstance(snapshot, dict):
                    latest_player = type(player_state).from_dict(snapshot)
                    for field in type(player_state).model_fields:
                        if field not in {"current_event_data", "last_story_rewrite", "resume_view"}:
                            setattr(player_state, field, getattr(latest_player, field))
                    # Keep all other slots from the locked snapshot, then bind
                    # only this slot to the edited prose in the same commit.
                    mark_scene_replacement(player_state)
            if snapshot_guard is not None and (game is None or not snapshot_guard(db)):
                raise StaleGameState("stale_event_prefetch")
            if merge_projection:
                self._merge_authoritative_projection_state(
                    db, game_id, player_state, game, confirmed_rewind=restore is not None
                )
            # An alternative first draft after a rewind can reuse the same
            # day without incrementing revision. Do not carry unkeyed art over.
            if game is not None:
                player_state.daily_chapter_length = game_chapter_length(game)
            payload = player_state.to_dict()
            if expected_profile is not None and game is not None:
                from src.services.image.collection_keys import retire_removed_cast

                previous = latest.state_json if latest is not None else game.initial_state
                if isinstance(previous, dict):
                    retire_removed_cast(db, game_id, with_saved_profile(previous, game.initial_state), payload)
            if restore is not None:
                payload["save_branch"] = uuid4().hex
                self._cancel_collection_images(
                    db, game_id, restore.user_id, "save_branch_superseded",
                    "已恢复存档，旧分支的收集图片任务已取消。",
                )
            visibility = None
            if preserve_collection_access:
                visibility = branch_visibility(db, game_id, player_state.save_branch, for_snapshot=True)
                if confirmed is not None or visibility is None or not visibility.restrict_display:
                    raise StaleGameState("stale_collection_access")
            if confirmed is not None:
                from src.database.collection_restore import restore_collection_images

                visibility = restore_collection_images(db, confirmed, payload, verified_images)
            self._protect_reused_scene_slot(
                db, game_id, payload, previous=latest.state_json if latest is not None else None,
                loaded_player=player_state if restore is None else None,
            )
            state = new_game_state(
                db, game_id=game_id,
                week=player_state.week,
                age=player_state.age,
                state_json=payload,
                confirmed=visibility,
            )
            if preserve_collection_access and not keeps_collection_access(db, game_id, visibility, state.collection_images):
                raise StaleGameState("stale_collection_access")
            db.add(state)

            # 更新 Game 表的 updated_at
            if game is None:
                game = db.query(Game).filter(Game.game_id == game_id).first()
            if game:
                game.updated_at = datetime.now(timezone.utc)  # type: ignore[assignment]
                logger.info(f"save_game_progress: Updated game {game_id} updated_at")
            else:
                logger.warning(
                    f"save_game_progress: Game {game_id} not found in database"
                )

            if commit_guard is not None:
                # Flush first. The snapshot guard may consume a prefetch or add a
                # receipt, so never repeat it to verify ownership after the writes.
                db.flush()
                with commit_guard:
                    db.commit()
            else:
                db.commit()
            if restore is not None:
                player_state.save_branch = payload["save_branch"]
            if "scene_versions" in payload:
                player_state.scene_versions = payload["scene_versions"]
            logger.info(f"save_game_progress: Successfully saved game_id={game_id}")

            # P3-存储优化：清理超出保留上限的旧自动快照。
            # 清理失败只记日志，绝不影响本次保存的结果。
            try:
                pruned = self._prune_old_auto_snapshots(db, game_id)
                if pruned:
                    logger.info(
                        f"save_game_progress: pruned {pruned} old auto snapshots for game_id={game_id}"
                    )
            except Exception as error:
                logger.warning("Prune failed game_id=%s error_type=%s", game_id, type(error).__name__)

            return True
        except (StaleGameState, StoryEditConflict):
            db.rollback()
            raise
        except Exception as e:
            emit_diagnostic("game_state_persistence", phase="save", outcome="failed", error=e,
                            game_id=game_id, persisted=False, error_code="PERSISTENCE_FAILED")
            logger.error(
                "save_game_progress: failed game_id=%s error_type=%s", game_id, type(e).__name__
            )
            db.rollback()
            return False
        finally:
            db.close()

    @staticmethod
    def _protect_reused_scene_slot(
        db: Session, game_id: int, payload: Dict[str, Any], *, previous: Optional[Dict[str, Any]] = None,
        loaded_player: Optional["PlayerState"] = None,
    ) -> None:
        """Retain legacy illustrations on an unchanged source, including plain re-saves."""
        from src.database.models import SceneImage
        from src.game.daily_timeline import is_daily_timeline

        current = payload.get("current_event_data")
        if not isinstance(current, dict) or not current:
            return
        if is_daily_timeline(payload):
            number = payload["timeline"].get("day_index")
            if type(number) is not int or number < 0:
                return
            week = number // 7
        else:
            week, number = payload.get("week", 0), payload.get("current_round", 0)
        slot = f"{week}:{number}"
        versions = payload.get("scene_versions") or {}
        if slot in versions:
            # A short weekly chapter can be rewritten while rebuilding its menu.
            # Its old edit marker outranks the text during image lookup. Rotate
            # only an inherited marker when publishing different playable prose.
            # A rewind supplies its own markers and has no previous snapshot here.
            if (
                previous and not is_daily_timeline(payload) and not is_daily_timeline(previous)
                and (previous.get("scene_versions") or {}).get(slot) == versions[slot]
            ):
                from src.game.daily_generation_intent import is_complete_daily_event
                from src.game.story_scene_version import retain_weekly_art

                prior = previous.get("current_event_data") or {}
                if isinstance(prior, dict) and is_complete_daily_event(current):
                    retain_weekly_art(versions, slot, prior, current)
            return
        legacy = db.query(SceneImage.scene_id).filter_by(
            game_id=game_id, week=week, round_number=number, source_key=None
        ).first()
        if not legacy:
            return

        from src.services.image.scene_source import saved_scene_state, scene_source

        from src.game.pending_weekly_scene import pending_weekly_scene

        saved = saved_scene_state(db, game_id, lock=True)
        # Day zero is also the original weekly slot. The first ordinary save
        # must compare the same loaded story that authorized its legacy art.
        pending = pending_weekly_scene(payload)
        if (
            loaded_player is not None and pending and pending.physical == (week, number)
            and ("week" not in saved or "current_round" not in saved)
            and saved.get("save_branch") == payload.get("save_branch")
            and pending.loaded_from(loaded_player, saved)
        ):
            saved = {"week": 0, "current_round": 0, **saved}
        prior_scene = scene_source(saved, week, number)
        candidate = scene_source(payload, week, number)
        if candidate.key and (prior_scene.key != candidate.key or not prior_scene.allow_legacy):
            payload.setdefault("scene_versions", {})[slot] = candidate.key

    @staticmethod
    def _projection_merge_enabled(player_state: "PlayerState") -> bool:
        from config.feature_flags import get_feature
        from src.game.daily_timeline import is_daily_timeline

        return get_feature("daily_world_projection_v1") and is_daily_timeline(
            player_state
        )

    @staticmethod
    def _lock_game_for_projection_merge(db: Any, game_id: int) -> Optional[Game]:
        bind = db.get_bind()
        if bind.dialect.name == "sqlite":
            updated = db.execute(
                text(
                    "UPDATE games SET updated_at = updated_at "
                    "WHERE game_id = :game_id"
                ),
                {"game_id": game_id},
            )
            if updated.rowcount != 1:
                return None
            return db.get(Game, game_id)
        return (
            db.query(Game)
            .filter(Game.game_id == game_id)
            .with_for_update()
            .one_or_none()
        )

    @staticmethod
    def _merge_authoritative_projection_state(
        db: Any,
        game_id: int,
        player_state: "PlayerState",
        game: Optional[Game],
        *,
        confirmed_rewind: bool = False,
    ) -> None:
        """Rebase a stale candidate onto the durable derived-state snapshot."""

        from src.game.state import PlayerState
        from src.game.world_projection_state import (
            apply_contiguous_world_projections,
            initialize_legacy_projection_baseline,
            projection_row_snapshot,
        )
        from src.services.daily_world_projection_repair import (
            repair_projection_only_identities,
        )
        from src.services.daily_world_projection_repository import DailyWorldProjectionRepository

        layer = player_state.world_projection_state
        rewind_state_id = layer.pop("rewind_from_state_id", None)
        rewind = None
        if (
            isinstance(rewind_state_id, int)
            and not isinstance(rewind_state_id, bool)
            and rewind_state_id > 0
        ):
            rewind = (
                db.query(GameState)
                .filter(
                    GameState.state_id == rewind_state_id,
                    GameState.game_id == game_id,
                    GameState.is_save_point.is_(True),
                )
                .one_or_none()
            )
        if confirmed_rewind or rewind is not None:
            StateRepository._prepare_projection_rewind(db, game_id, player_state)
        else:
            latest = (
                db.query(GameState)
                .filter(GameState.game_id == game_id)
                .order_by(GameState.state_id.desc())
                .first()
            )
            state_data = (
                latest.state_json
                if latest is not None
                else getattr(game, "initial_state", None)
            )
            if isinstance(state_data, dict):
                durable = PlayerState.from_dict(dict(state_data))
                player_state.world_projection_state = deepcopy(
                    durable.world_projection_state
                )

        rows = [
            projection_row_snapshot(row)
            for row in (
                db.query(DailyWorldProjection)
                .filter(DailyWorldProjection.game_id == game_id)
                .order_by(
                    DailyWorldProjection.day_index,
                    DailyWorldProjection.revision.desc(),
                    DailyWorldProjection.projection_id,
                )
                .all()
            )
        ]
        projection_only_identities = repair_projection_only_identities(db, game_id)
        initialize_legacy_projection_baseline(
            player_state,
            blocked_days=tuple(row.day_index for row in rows),
        )

        applied_through = int(
            player_state.world_projection_state.get("applied_through_day_index", -1)
        )
        for record in player_state.day_history:
            if (
                isinstance(record, dict)
                and isinstance(record.get("day_index"), int)
                and not isinstance(record.get("day_index"), bool)
                and record["day_index"] > applied_through
                and "world_projection_identity" in record
            ):
                record["world_projection_status"] = "pending"

        for source in player_state.world_projection_state.get("applied_sources", []):
            if not isinstance(source, dict):
                continue
            matches = [
                record
                for record in player_state.day_history
                if isinstance(record, dict)
                and record.get("event_id") == source.get("event_id")
                and record.get("revision") == source.get("revision")
                and record.get("day_index") == source.get("day_index")
            ]
            if len(matches) != 1 or matches[0].get("choice_option_index") != source.get(
                "option_index"
            ):
                raise ValueError("world_projection_choice_conflict")
            matching_rows = [
                row
                for row in rows
                if row.event_id == source.get("event_id")
                and row.revision == source.get("revision")
                and row.day_index == source.get("day_index")
                and row.source_hash == source.get("source_hash")
            ]
            if len(matching_rows) != 1:
                raise ValueError("world_projection_source_missing")
            row = matching_rows[0]
            source_key = (
                row.event_id,
                row.revision,
                row.day_index,
                row.source_hash,
                source.get("option_index"),
            )
            if source_key in projection_only_identities:
                continue
            matches[0]["world_projection_id"] = row.projection_id
            matches[0]["world_projection_identity"] = {
                "event_id": row.event_id,
                "revision": row.revision,
                "day_index": row.day_index,
                "source_hash": row.source_hash,
            }
            matches[0]["world_projection_status"] = "applied"
        apply_contiguous_world_projections(
            player_state,
            rows,
            projection_only_identities=projection_only_identities,
            record_policy=DailyWorldProjectionRepository(db).record_application_policy,
        )

    @staticmethod
    def _prepare_projection_rewind(
        db: Any, game_id: int, player_state: "PlayerState"
    ) -> None:
        """Truncate derived future rows while retaining the save-point branch."""

        from src.game.world_projection_schema import compute_projection_source_hash

        layer = player_state.world_projection_state
        boundary = int(layer.get("applied_through_day_index", -1))
        layer["applied_sources"] = [
            deepcopy(source)
            for source in layer.get("applied_sources", [])
            if isinstance(source, dict)
            and isinstance(source.get("day_index"), int)
            and not isinstance(source.get("day_index"), bool)
            and source["day_index"] <= boundary
        ]
        layer["projected_through_day_index"] = min(
            int(layer.get("projected_through_day_index", boundary)), boundary
        )
        layer["pending_from_day_index"] = None
        layer["oldest_pending_at"] = None

        saved_identities: dict[tuple[str, int, int], str] = {}

        def retain_identity(record: dict[str, Any], fallback_day: Any = None) -> None:
            event_id = record.get("event_id")
            revision = record.get("revision", 1)
            story = record.get("event_description", record.get("story"))
            options = record.get("options")
            day_index = record.get("day_index", fallback_day)
            if (
                isinstance(event_id, str)
                and event_id.strip()
                and isinstance(revision, int)
                and not isinstance(revision, bool)
                and revision >= 1
                and isinstance(day_index, int)
                and not isinstance(day_index, bool)
                and day_index > boundary
                and isinstance(story, str)
                and isinstance(options, list)
            ):
                saved_identities[(event_id, revision, day_index)] = (
                    compute_projection_source_hash(story, options)
                )

        for record in player_state.day_history:
            if (
                isinstance(record, dict)
                and record.get("world_projection_status") == "pending"
            ):
                retain_identity(record)

        current = player_state.current_event_data
        if isinstance(current, dict):
            timeline = (
                player_state.timeline if isinstance(player_state.timeline, dict) else {}
            )
            retain_identity(current, timeline.get("day_index"))

        now = datetime.utcnow()
        future_rows = (
            db.query(DailyWorldProjection)
            .filter(
                DailyWorldProjection.game_id == game_id,
                DailyWorldProjection.day_index > boundary,
            )
            .all()
        )
        for row in future_rows:
            row_identity = (row.event_id, row.revision, row.day_index)
            saved_hash = saved_identities.get(row_identity)
            if saved_hash is not None:
                row.source_hash = saved_hash
                row.status = "pending"
                row.story_patch_json = None
                row.option_patches_json = None
                row.coverage_json = None
                row.attempt_count = 0
                row.next_attempt_at = now
                row.error_code = None
                row.applied_at = None
            else:
                row.status = "superseded"
            row.lease_owner = None
            row.lease_expires_at = None
            row.updated_at = now

    def _prune_old_auto_snapshots(self, db, game_id: int) -> int:
        """删除超出保留上限的旧自动快照，手动存档点（is_save_point=True）永不删除。

        自动快照判断：is_save_point 为 False 或 NULL（旧数据兼容）。
        在保存成功后的独立事务中清理，返回删除的行数。
        """
        keep = self.AUTO_SNAPSHOT_KEEP_COUNT
        if keep <= 0:
            return 0

        auto_filter = or_(
            GameState.is_save_point.is_(False),
            GameState.is_save_point.is_(None),
        )
        # Select the cutoff inside DELETE. A separate read could miss a
        # concurrent rewind, including one that reused a lower SQLite rowid.
        oldest_kept = (
            db.query(GameState.state_id)
            .filter(GameState.game_id == game_id, auto_filter)
            .order_by(GameState.state_id.desc())
            .offset(keep - 1)
            .limit(1)
            .scalar_subquery()
        )
        deleted = (
            db.query(GameState)
            .filter(
                GameState.game_id == game_id,
                auto_filter,
                GameState.state_id < oldest_kept,
            )
            .delete(synchronize_session=False)
        )
        db.commit()
        if deleted:
            from src.services.image.collection_retirement import release_retired_images

            release_retired_images(db, game_id)
        return int(deleted)

    @staticmethod
    def save_story_origin_progress_in_session(
        db,
        game_id: int,
        user_id: int,
        player_state: "PlayerState",
        expected_revision: Optional[int] = None,
        expected_profile: Optional[ProfileRevision] = None,
    ) -> None:
        """Commit an origin snapshot and invalidate all old-origin assets together."""
        # Use the same writer lock as collection changes, including on SQLite.
        game = StateRepository._lock_game_for_projection_merge(db, game_id)
        if game is None or game.user_id != user_id:
            if expected_profile is not None:
                raise StoryOriginRevisionConflict("story_origin_revision_conflict")
            raise ValueError("game_not_found")

        latest = (
            db.query(GameState)
            .filter(GameState.game_id == game_id)
            .order_by(GameState.state_id.desc())
            .first()
        )
        current_state = latest.state_json if latest is not None else game.initial_state
        if not isinstance(current_state, dict):
            current_state = {}
        if story_origin_is_locked(current_state):
            raise StoryOriginLocked("story_origin_locked")
        if expected_profile is not None and ProfileRevision.capture(game, latest) != expected_profile:
            raise StoryOriginRevisionConflict("story_origin_revision_conflict")
        if current_state.get("save_branch") != player_state.save_branch:
            raise StaleGameState("stale_save_branch")

        from config.prompts._helpers import scene_era_label
        from src.game.story_origin import normalize_legacy_story_origin
        from src.services.image.collection_keys import origin_image_scope

        current_settings = current_state.get("character_settings")
        if not isinstance(current_settings, dict):
            current_settings = {}
        current_origin, _ = normalize_legacy_story_origin(current_settings)
        if expected_revision is not None and current_origin["revision"] != expected_revision:
            raise StoryOriginRevisionConflict("story_origin_revision_conflict")

        game.updated_at = datetime.now(timezone.utc)
        game.narrative_style_id = None
        # Match the era cue used to render collection cards. An age-only
        # change leaves that art valid. Retire old references, not files,
        # before the new snapshot can bind them to a different world.
        previous_era = scene_era_label({"story_origin": current_origin})
        changed = previous_era != scene_era_label(player_state.character_settings)
        db.query(Image).filter(
            Image.game_id == game_id,
            Image.is_active.is_(True),
            origin_image_scope(with_saved_profile(current_state, game.initial_state) if changed else None),
        ).update({"is_active": False}, synchronize_session=False)
        db.query(PortraitImageGenerationJob).filter(
            PortraitImageGenerationJob.game_id == game_id,
            PortraitImageGenerationJob.user_id == user_id,
            PortraitImageGenerationJob.status.in_(("queued", "running")),
        ).update(
            {
                "status": "failed",
                "error_code": "story_origin_superseded",
                "error_message": "故事起点已更新，旧人物形象任务已作废",
            },
            synchronize_session=False,
        )
        StateRepository._cancel_collection_images(
            db, game_id, user_id, "story_origin_superseded",
            "故事起点已更新，已取消旧的收集图片任务。",
        )
        player_state.daily_chapter_length = game_chapter_length(game)
        db.add(
            new_game_state(
                db, game_id=game_id,
                week=player_state.week,
                age=player_state.age,
                state_json=player_state.to_dict(),
            )
        )
        db.commit()

    @staticmethod
    def _cancel_collection_images(
        db: Session, game_id: int, user_id: int, code: str, message: str
    ) -> None:
        # Release old work in the same transaction as the new story head.
        db.query(CollectionImageJob).filter(
            CollectionImageJob.game_id == game_id,
            CollectionImageJob.user_id == user_id,
            CollectionImageJob.active_key.isnot(None),
        ).update(
            {
                "active_key": None,
                "status": "cancelled",
                "error_code": code,
                "error_message": message,
            },
            synchronize_session=False,
        )

    def save_story_origin_progress(
        self,
        game_id: int,
        user_id: int,
        player_state: "PlayerState",
        expected_revision: Optional[int] = None,
        expected_profile: Optional[ProfileRevision] = None,
    ) -> bool:
        db = SessionLocal()
        try:
            self.save_story_origin_progress_in_session(
                db,
                game_id,
                user_id,
                player_state,
                expected_revision=expected_revision,
                expected_profile=expected_profile,
            )
            return True
        except (StoryOriginLocked, StoryOriginRevisionConflict):
            db.rollback()
            raise
        except Exception as exc:
            logger.error(
                "Failed to save story origin game_id=%s error_type=%s", game_id, type(exc).__name__
            )
            db.rollback()
            return False
        finally:
            db.close()

    def load_saved_game(self, game_id: int, user_id: int) -> Optional[Dict[str, Any]]:
        saved = self.load_profile_source(game_id, user_id)
        return saved[0] if saved is not None else None

    def load_profile_source(
        self, game_id: int, user_id: int,
    ) -> Optional[tuple[Dict[str, Any], ProfileRevision]]:
        """Read data and its version together, including for a game without a snapshot."""
        db = SessionLocal()
        try:
            # 验证游戏属于该用户
            game = (
                db.query(Game)
                .filter(Game.game_id == game_id, Game.user_id == user_id)
                .first()
            )

            if not game:
                return None

            # state_id is the authoritative append order; timestamps may tie or rewind.
            latest_state = (
                db.query(GameState)
                .filter(GameState.game_id == game_id)
                .order_by(GameState.state_id.desc())
                .first()
            )

            raw = latest_state.state_json if latest_state else game.initial_state
            if not isinstance(raw, dict):
                return None
            version = ProfileRevision.capture(game, latest_state)
            if not raw:
                return {}, version
            from src.database.weekly_scene_history import recover_weekly_art

            state_data = recover_weekly_art(db, game_id, dict(raw))
            state_data["_game_id"] = game_id
            # A preference change can be newer than the last saved chapter.
            state_data.pop("daily_chapter_length", None)
            state_data.update(version.settings)
            return with_saved_profile(state_data, game.initial_state), version
        finally:
            db.close()

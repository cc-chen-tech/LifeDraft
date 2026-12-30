"""Session management service - unified session get/restore logic.

This module consolidates the duplicated session restoration logic that was
previously scattered across gameplay.py and games.py.

Usage:
    from src.api.services.session_service import session_service

    session = session_service.get_or_restore(game_id, user_id)
"""

import asyncio
import logging
import threading
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, Optional

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from src.api.services.daily_worker_save import bind_daily_worker, recover_interrupted_generation
from src.api.services.event_generation_operation import EventGenerationConflict
from src.api.services.generation_snapshot import STALE
from src.api.session_store import GameLoopSession, session_store
from src.database.models import Game, SessionLocal
from src.database.singletons import get_game_db
from src.database.state_repository import latest_snapshot_branch
from src.game.daily_timeline import is_daily_timeline
from src.game.game_loop import GameLoop
from src.game.story_edit import story_source_digest
from src.observability.request_context import bind_current_context
from src.utils.language import detect_language_from_state

logger = logging.getLogger(__name__)


class SessionPoolTimeout(HTTPException):
    """Restore could not obtain a connection. A read-only caller may retry."""


def require_confirmed_session(session: Optional[GameLoopSession]) -> None:
    """A settings change may target a dormant game, never a temporary preview."""
    if getattr(session, "preview", None) is not None:
        raise HTTPException(status_code=409, detail="save_point_confirmation_required")


def require_owned_game(
    game_id: int, user_id: Optional[int], owner: Optional[GameLoopSession] = None,
) -> None:
    """A remote delete cannot evict this worker. Check after reading the snapshot."""
    loop = owner.game_loop if owner is not None else None
    with SessionLocal() as db:
        live = db.query(Game.game_id).filter_by(game_id=game_id, user_id=user_id).first()
    if live is None:
        if owner is not None and loop is not None:
            session_store.remove_if_current(owner, loop)
        raise HTTPException(status_code=404, detail="Game not found")


def current_read_session(game_id: int, user_id: Optional[int]) -> GameLoopSession:
    """A second load may have won during I/O. Never hand out a retired loop or preview."""
    current = session_store.get(game_id, user_id)
    require_confirmed_session(current)
    if current is None:
        raise HTTPException(status_code=409, detail=STALE)
    return current


def _require_saved_branch(source_branch: str, saved: Optional[Dict[str, Any]]) -> None:
    if not saved or (saved.get("save_branch") or "original") != source_branch:
        raise HTTPException(status_code=409, detail=STALE)


def _require_current_branch(
    game_id: int, expected: str, *, owner: Optional[tuple[GameLoopSession, GameLoop]] = None,
) -> None:
    # A hot worker only needs the latest branch, never the full story and history.
    with SessionLocal() as db:
        branch = latest_snapshot_branch(db, game_id)
    if branch is None:
        # An unpersisted draft cannot authorize a write. Its absence also
        # cannot prove a rewind, so keep the in-memory owner intact.
        initial = get_game_db().load_game_state(game_id)
        if not initial:
            raise HTTPException(status_code=409, detail=STALE)
        branch = initial.get("save_branch")
    if (branch or "original") != expected:
        if owner is not None:
            session_store.remove_if_current(*owner)
        raise HTTPException(status_code=409, detail=STALE)


class StoryDeliveryUnavailable(HTTPException):
    """A committed result may still be replayable after a transient read failure."""

    def __init__(self) -> None:
        super().__init__(status_code=503, detail="Could not verify the saved story. Please retry.")


@asynccontextmanager
async def story_delivery(
    session: GameLoopSession, loop: GameLoop, source_branch: Optional[str],
) -> AsyncIterator[None]:
    """A rewind may supersede a saved result or a provider error before delivery."""
    try:
        yield
    finally:
        if source_branch is not None:
            if session.retired or session.game_loop is not loop:
                raise EventGenerationConflict(STALE)
            try:
                await asyncio.to_thread(
                    _require_current_branch, session.game_id, source_branch, owner=(session, loop)
                )
            except HTTPException as exc:
                raise EventGenerationConflict(STALE) from exc
            except SQLAlchemyError as exc:
                raise StoryDeliveryUnavailable() from exc
            # put() can reuse the wrapper while the branch lookup is in flight.
            if (
                not session_store.allows_delivery(session, loop)
                or loop.player_state is None or (loop.player_state.save_branch or "original") != source_branch
            ):
                raise EventGenerationConflict(STALE)


def regeneration_replay_only(loop: GameLoop, source_digest: Optional[str]) -> bool:
    """A matching digest includes the branch. Older digests can only recover a receipt."""
    branch = getattr(loop.player_state, "save_branch", None)
    return bool(branch) and (
        not source_digest or loop.current_event is None
        or source_digest != story_source_digest(loop.current_event, branch)
    )


def discard_rewound_session(session: Optional[GameLoopSession], loop: GameLoop) -> None:
    """A rejected story operation can be the first signal of a rewind on another worker."""
    if session is None or session.retired or session.game_loop is not loop or loop.player_state is None:
        return
    try:
        _require_current_branch(
            session.game_id, loop.player_state.save_branch or "original", owner=(session, loop)
        )
    except HTTPException:
        return
    except Exception as exc:
        # A failed cleanup cannot mask the original conflict.
        logger.warning("Could not verify story branch error_type=%s", type(exc).__name__)


def bind_cold_session(
    game_id: int, user_id: Optional[int], loop: GameLoop, language: str,
    state_data: Dict[str, Any], *, story_action: bool = False,
) -> GameLoopSession:
    """Publish only a current, privately loaded candidate. Only the winner may run recovery."""
    owner = None
    try:
        current = session_store.get(game_id, user_id)
        if current is None:
            _require_current_branch(game_id, state_data.get("save_branch") or "original")
        if not story_action:
            require_owned_game(game_id, user_id, current)
            if current is not None:
                current = current_read_session(game_id, user_id)
        if current is None:
            # A cold story request can be a receipt lookup, including one
            # superseded before delivery. Only a game load owns recovery of
            # older days. A new settlement queues its own work after commit.
            if story_action:
                loop.defer_daily_workers()
            current = session_store.put(
                game_id, loop, user_id=user_id, language=language, only_if_absent=True
            )
        if current.game_loop is not loop:
            require_confirmed_session(current)
            if story_action:
                raise HTTPException(status_code=409, detail=STALE)
            return current

        owner = current
        recover_interrupted_generation(loop, game_id, session=owner)
        if owner.retired or owner.game_loop is not loop:
            raise HTTPException(status_code=409, detail=STALE)
        if not story_action:
            loop.resume_daily_workers(state_data)
        return owner
    except Exception:
        if owner is not None:
            session_store.remove_if_current(owner, loop)
            owner = None
        raise
    finally:
        if owner is None:
            loop.shutdown()


class SessionService:
    """统一的会话管理服务。

    提供：
    - 获取内存中的 session
    - 自动从数据库恢复已过期的 session
    - 创建新 session

    Example:
        session = session_service.get_or_restore(game_id=1, user_id=1)
        game_loop = session.game_loop
    """

    def get(self, game_id: int, user_id: Optional[int] = None) -> Optional[GameLoopSession]:
        """获取内存中的 session，不自动恢复。

        Args:
            game_id: 游戏 ID
            user_id: 用户 ID（可选）

        Returns:
            GameLoopSession 或 None（如果不存在或已过期）
        """
        return session_store.get(game_id, user_id)

    def get_or_restore(
        self, game_id: int, user_id: Optional[int] = None, *,
        source_branch: Optional[str] = None, unbound_story: bool = False,
        regeneration_source: Optional[str] = None,
    ) -> GameLoopSession:
        """获取 session，如果不存在则从数据库恢复。

        Args:
            game_id: 游戏 ID
            user_id: 用户 ID（可选）

        Returns:
            GameLoopSession

        Raises:
            HTTPException: 404 如果游戏不存在
        """
        session = session_store.get(game_id, user_id)
        require_confirmed_session(session)
        if session is not None:
            if source_branch is not None or unbound_story:
                loop = session.game_loop
                state = loop.player_state
                if state is None:
                    raise HTTPException(status_code=409, detail=STALE)
                branch = state.save_branch or "original"
                # A stale client cannot evict a healthy worker. A persistent
                # branch mismatch alone can invalidate this exact owner.
                _require_current_branch(game_id, branch, owner=(session, loop))
                if source_branch is not None and source_branch != branch:
                    raise HTTPException(status_code=409, detail=STALE)
            return session

        # 内存中没有 session，尝试从数据库恢复
        # 改为 DEBUG 级别，避免正常情况下的日志噪音
        logger.debug(
            f"Session not in memory for game_id={game_id}, attempting auto-restore from database..."
        )
        return self._restore_from_database(
            game_id, user_id, source_branch=source_branch, unbound_story=unbound_story,
            regeneration_source=regeneration_source,
        )

    def _restore_from_database(
        self, game_id: int, user_id: Optional[int], *,
        source_branch: Optional[str] = None, unbound_story: bool = False,
        regeneration_source: Optional[str] = None,
    ) -> GameLoopSession:
        """从数据库恢复游戏状态到内存 session。

        Args:
            game_id: 游戏 ID
            user_id: 用户 ID（可选）

        Returns:
            GameLoopSession

        Raises:
            HTTPException: 404 如果游戏不存在
        """
        try:
            db = get_game_db()
            state_data = db.load_saved_game(game_id, user_id)  # type: ignore[arg-type]

            if state_data is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Game not found or not owned by user: game_id={game_id}",
                )

            # Restoring a session can persist interrupted generation and restart workers.
            if source_branch is not None:
                _require_saved_branch(source_branch, state_data)

            # Determine language from state
            language = detect_language_from_state(state_data)

            # Create GameLoop and load state
            game_loop = GameLoop(language=language)
            bind_daily_worker(game_loop, game_id)
            game_loop.load_game(state_data, resume_workers=False)
            if unbound_story and regeneration_replay_only(game_loop, regeneration_source):
                # Receipt lookups must not adopt the save or schedule recovery.
                require_confirmed_session(session_store.get(game_id, user_id))
                return GameLoopSession(game_loop, game_id, user_id, language=language)
            story_action = source_branch is not None or unbound_story
            session = bind_cold_session(
                game_id, user_id, game_loop, language, state_data, story_action=story_action,
            )
            if session.game_loop is not game_loop:
                return session
            logger.info(
                f"Auto-restored session from database: game_id={game_id}, has_current_event={game_loop.current_event is not None}"
            )

            # A queued command can be a receipt replay or be superseded before
            # delivery. Only an ordinary restore should launch speculative image work.
            if story_action:
                return session

            # ★ 检查并补充缺失的场景插画（改为异步延迟执行，避免阻塞 API 响应）
            def check_illustrations() -> None:
                if not session.retired and session.game_loop is game_loop:
                    self._check_and_generate_missing_illustrations(game_id, game_loop, state_data)

            timer = threading.Timer(0, check_illustrations)
            timer.daemon = True
            timer.start()

            return session

        except HTTPException:
            raise
        except Exception as e:
            # P0-可观测性修复：DB 故障 / 状态解析失败是服务端问题，不能伪装成"游戏不存在"。
            # 只有上面的显式 HTTPException（state_data is None）才映射 404。
            logger.error(f"Failed to auto-restore session for game_id={game_id}: {e}", exc_info=True)
            error = SessionPoolTimeout if isinstance(e, PoolTimeout) else HTTPException
            raise error(
                status_code=500,
                detail=f"Failed to restore game session for game_id={game_id}. Please try again later.",
            )

    def put(
        self,
        game_id: int,
        game_loop: GameLoop,
        user_id: Optional[int] = None,
        language: str = "zh",
    ) -> GameLoopSession:
        """创建或更新 session。

        Args:
            game_id: 游戏 ID
            game_loop: GameLoop 实例
            user_id: 用户 ID（可选）
            language: 语言代码

        Returns:
            GameLoopSession
        """
        return session_store.put(game_id, game_loop, user_id=user_id, language=language)

    def remove(self, game_id: int, user_id: Optional[int] = None) -> bool:
        """移除 session。

        Args:
            game_id: 游戏 ID
            user_id: 用户 ID（可选）

        Returns:
            bool: 是否成功移除
        """
        return session_store.remove(game_id, user_id)

    def _check_and_generate_missing_illustrations(
        self,
        game_id: int,
        game_loop: GameLoop,
        state_data: Dict[str, Any],
    ) -> None:
        """
        检查并补充缺失的场景插画。

        在 session 恢复后调用，检查当前轮次和历史轮次的插画是否存在，
        如果不存在或文件丢失则触发后台生成。

        Args:
            game_id: 游戏 ID
            game_loop: GameLoop 实例
            state_data: 游戏状态数据
        """
        try:
            from src.services.image_storage import ImageStorageService

            db = SessionLocal()  # ★ 使用 SessionLocal 获取真正的 SQLAlchemy session
            image_storage = ImageStorageService()

            try:
                player_state = game_loop.player_state
                if player_state is None:
                    return
                current_week = player_state.week
                current_round = player_state.current_round

                # 1. 检查人物形象图片是否存在
                self._check_character_images(
                    db=db,
                    game_id=game_id,
                    player_state=player_state,
                    image_storage=image_storage,
                    character_settings=player_state.character_settings,
                )

                # 2. 检查当前轮次的插画
                # 如果有 current_event，说明正在显示事件，需要 event 阶段的插画
                # 如果没有 current_event 但有上一轮记录，需要 result 阶段的插画

                # 日历存档由按日期查询的场景接口补图，旧轮次字段不会随日期推进。
                if game_loop.current_event and not is_daily_timeline(player_state):
                    # 正在显示事件选项，检查 event 阶段插画
                    self._check_and_generate_illustration(
                        db=db,
                        game_id=game_id,
                        week=current_week,
                        round_number=current_round,
                        stage="event",
                        story_text=game_loop.current_event.event_description,
                        # The timer and the render thread can each outlive this restore.
                        expected_branch=state_data.get("save_branch") or "original",
                        character_settings=player_state.character_settings,
                        player_name=player_state.player_name,
                        image_storage=image_storage,
                    )

                # 3. 检查最近的历史轮次插画（最近5轮）
                self._check_recent_scene_images(
                    db=db,
                    game_id=game_id,
                    player_state=player_state,
                    image_storage=image_storage,
                )

                logger.info(f"[SessionService] Illustration check completed for game_id={game_id}")

            except Exception as inner_e:
                logger.warning(f"[SessionService] Illustration query failed: {inner_e}")
            finally:
                db.close()  # ★ 确保关闭 session

        except Exception as e:
            # 图片生成失败不应该影响 session 恢复
            logger.warning(f"[SessionService] Failed to check/generate illustrations: {e}")

    def _check_character_images(
        self,
        db,
        game_id: int,
        player_state,
        image_storage,
        character_settings: Dict[str, Any],
    ) -> None:
        """
        检查人物形象图片是否存在，如果不存在或文件丢失则重新生成。

        Args:
            db: 数据库会话
            game_id: 游戏 ID
            player_state: 玩家状态
            image_storage: 图片存储服务
            character_settings: 角色设定
        """
        from src.database.models import Image as ImageModel

        # 获取所有人物形象图片
        character_images = (
            db.query(ImageModel)
            .filter(
                ImageModel.game_id == game_id,
                ImageModel.image_type == "character",
                ImageModel.is_active is True,
            )
            .all()
        )

        missing_images = []
        for img in character_images:
            # 检查文件是否存在
            if not image_storage.image_exists(img.storage_path, img.storage_type):
                logger.warning(
                    f"[SessionService] Character image file missing: "
                    f"image_id={img.image_id}, entity_name={img.entity_name}, "
                    f"storage_path={img.storage_path}"
                )
                missing_images.append(img)

        if missing_images:
            logger.info(
                f"[SessionService] Found {len(missing_images)} missing character images, triggering regeneration..."
            )
            # 标记丢失的图片为非活跃
            for img in missing_images:
                img.is_active = False
            db.commit()

            # 触发后台重新生成人物形象
            self._trigger_character_image_regeneration(
                game_id=game_id,
                missing_images=missing_images,
                character_settings=character_settings,
            )

    def _check_recent_scene_images(
        self,
        db,
        game_id: int,
        player_state,
        image_storage,
    ) -> None:
        """
        检查最近的历史轮次场景插画是否存在。

        Args:
            db: 数据库会话
            game_id: 游戏 ID
            player_state: 玩家状态
            image_storage: 图片存储服务
        """
        from src.database.models import SceneImage

        # 获取最近的场景插画记录
        recent_scenes = (
            db.query(SceneImage)
            .filter(
                SceneImage.game_id == game_id,
            )
            .order_by(SceneImage.scene_id.desc())
            .limit(10)
            .all()
        )

        missing_scenes = []
        for scene in recent_scenes:
            if not image_storage.image_exists(scene.storage_path, scene.storage_type):
                week_display = f"第{scene.week + 1}周" if scene.week is not None else "未知周"
                logger.warning(
                    f"[SessionService] Scene image file missing: "
                    f"scene_id={scene.scene_id}, {week_display}, round={scene.round_number}, "
                    f"storage_path={scene.storage_path}"
                )
                missing_scenes.append(scene)

        if missing_scenes:
            logger.info(f"[SessionService] Found {len(missing_scenes)} missing scene images")
            # 标记丢失的场景图片
            for scene in missing_scenes:
                # 不删除记录，但标记为需要重新生成
                scene.importance_score = "missing"
            db.commit()

    def _trigger_character_image_regeneration(
        self,
        game_id: int,
        missing_images: list,
        character_settings: Dict[str, Any],
    ) -> None:
        """
        在后台线程中触发人物形象重新生成。

        Args:
            game_id: 游戏 ID
            missing_images: 缺失的图片列表
            character_settings: 角色设定
        """

        def regenerate_in_background():
            try:
                from src.ai.image_client import ImageClient
                from src.services.image_service import ImageService
                from src.services.image_storage import ImageStorageService

                db = SessionLocal()
                try:
                    image_client = ImageClient()
                    storage_service = ImageStorageService()
                    image_service = ImageService(
                        db=db,
                        image_client=image_client,
                        storage_service=storage_service,
                    )

                    for img in missing_images:
                        try:
                            # 尝试重新生成
                            logger.info(
                                f"[SessionService] Regenerating character image: "
                                f"entity_name={img.entity_name}"
                            )

                            # 从 metadata 提取角色设定
                            metadata = img.metadata_json or {}
                            char_settings = metadata.get("characterSettings", character_settings)

                            # 构建描述
                            description = img.prompt_text or "一个普通人"
                            era = "现代"
                            if char_settings:
                                era = self._extract_era_from_settings(char_settings) or "现代"

                            new_images = image_service.generate_character_image(
                                game_id=game_id,
                                name=img.entity_name,
                                description=description,
                                era=era,
                                entity_key=img.entity_key,
                                metadata=metadata,
                                num_images=1,
                            )

                            if new_images:
                                logger.info(
                                    f"[SessionService] Character image regenerated: "
                                    f"entity_name={img.entity_name}, new_image_id={new_images[0].image_id}"
                                )

                        except Exception as img_e:
                            logger.error(
                                f"[SessionService] Failed to regenerate character image "
                                f"entity_name={img.entity_name}: {img_e}"
                            )

                finally:
                    db.close()

            except Exception as e:
                logger.error(
                    f"[SessionService] Failed to regenerate character images in background: {e}"
                )

        # 启动后台线程
        thread = threading.Thread(
            target=bind_current_context(regenerate_in_background), daemon=True
        )
        thread.start()

    def _extract_era_from_settings(self, char_settings: Dict[str, Any]) -> Optional[str]:
        """从角色设定中提取时代名称"""
        era = char_settings.get("era")
        if era:
            if isinstance(era, dict):
                era_name = era.get("era_name")
                if era_name and era_name.strip():
                    return era_name.strip()  # type: ignore[no-any-return]

                era_desc = era.get("era_description")
                if era_desc and era_desc.strip():
                    desc = era_desc.strip()
                    for sep in ["。", "，", ",", "."]:
                        if sep in desc:
                            desc = desc.split(sep)[0]
                            break
                    if len(desc) > 30:
                        desc = desc[:30]
                    return desc  # type: ignore[no-any-return]

                return None
            elif isinstance(era, str):
                if len(era) > 30:
                    return era[:30]
                return era
        return None

    def _check_and_generate_illustration(
        self,
        db,
        game_id: int,
        week: int,
        round_number: int,
        stage: str,
        story_text: str,
        character_settings: Dict[str, Any],
        player_name: str,
        image_storage=None,
        expected_branch: Optional[str] = None,
    ) -> None:
        """
        检查指定轮次的插画是否存在，如果不存在或文件丢失则触发后台生成。

        Args:
            db: 数据库会话
            game_id: 游戏 ID
            week: 周数
            round_number: 轮次
            stage: 阶段 (event/result)
            story_text: 故事文本
            character_settings: 角色设定
            player_name: 玩家名称
            image_storage: 图片存储服务（用于检查文件存在）
        """
        from src.database.models import SceneImage

        # 检查插画记录是否存在
        existing = (
            db.query(SceneImage)
            .filter(
                SceneImage.game_id == game_id,
                SceneImage.week == week,
                SceneImage.round_number == round_number,
                SceneImage.stage == stage,
            )
            .first()
        )

        if existing:
            # 检查文件是否真实存在
            if image_storage and existing.storage_path:
                if not image_storage.image_exists(existing.storage_path, existing.storage_type):
                    logger.warning(
                        f"[SessionService] Scene image file missing: "
                        f"scene_id={existing.scene_id}, storage_path={existing.storage_path}, "
                        f"triggering regeneration..."
                    )
                    # 标记为丢失，触发重新生成
                    existing.importance_score = "missing"
                    db.commit()
                    # 继续执行生成逻辑
                else:
                    week_display = f"第{week + 1}周" if week is not None else "未知周"
                    logger.debug(
                        f"[SessionService] 插画已存在且有效: "
                        f"game={game_id}, {week_display}, round={round_number}, stage={stage}"
                    )
                    return
            else:
                # 没有存储服务，只检查记录
                week_display = f"第{week + 1}周" if week is not None else "未知周"
                logger.debug(
                    f"[SessionService] 插画记录已存在: "
                    f"game={game_id}, {week_display}, round={round_number}, stage={stage}"
                )
                return

        week_display = f"第{week + 1}周" if week is not None else "未知周"
        logger.info(
            f"[SessionService] 检测到缺失插画: "
            f"game={game_id}, {week_display}, round={round_number}, stage={stage}, "
            f"触发生成..."
        )

        # 触发后台生成
        self._trigger_illustration_generation(
            game_id=game_id,
            week=week,
            round_number=round_number,
            stage=stage,
            story_text=story_text,
            character_settings=character_settings,
            player_name=player_name,
            **({"expected_branch": expected_branch} if expected_branch is not None else {}),
        )

    def _trigger_illustration_generation(
        self,
        game_id: int,
        week: int,
        round_number: int,
        stage: str,
        story_text: str,
        character_settings: Dict[str, Any],
        player_name: str,
        expected_branch: Optional[str] = None,
    ) -> None:
        """
        在后台线程中触发生成插画。

        Args:
            game_id: 游戏 ID
            week: 周数
            round_number: 轮次
            stage: 阶段 (event/result)
            story_text: 故事文本
            character_settings: 角色设定
            player_name: 玩家名称
        """

        def generate_in_background():
            try:
                from src.ai.image_client import ImageClient
                from src.game.round.illustration_service import \
                    RoundIllustrationService
                from src.services.image.scene_references import queued_images
                from src.services.image_storage import ImageStorageService

                # 创建新的数据库会话（在线程中）
                db = SessionLocal()

                try:
                    image_client = ImageClient()
                    image_storage = ImageStorageService()
                    illustration_service = RoundIllustrationService(
                        image_client=image_client,
                        image_storage=image_storage,
                        db_session=db,
                    )

                    existing_image_list = queued_images(db, game_id, active_only=False, include_paths=True)

                    # 生成插画
                    illustration_service._generate_round_illustration_sync(
                        game_id=game_id,
                        round_number=round_number,
                        story_text=story_text,
                        character_settings=character_settings,
                        player_name=player_name,
                        existing_images=existing_image_list,
                        expected_branch=expected_branch,
                        stage=stage,
                        week=week,
                    )

                    week_display = f"第{week + 1}周" if week is not None else "未知周"
                    logger.info(
                        f"[SessionService] 后台插画生成完成: game={game_id}, {week_display}, round={round_number}, stage={stage}"
                    )

                finally:
                    db.close()

            except Exception as e:
                logger.error(f"[SessionService] Failed to generate illustration in background: {e}")

        # 启动后台线程
        thread = threading.Thread(
            target=bind_current_context(generate_in_background), daemon=True
        )
        thread.start()


# 全局单例
session_service = SessionService()

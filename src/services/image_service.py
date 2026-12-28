"""Image service - 图像生成调度服务.

协调图像生成、存储和数据库记录。
重构版本：委托给专门的子服务处理。
"""

import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Sequence, Union

from sqlalchemy.orm import Session

from config.prompts._helpers import scene_era_label, scene_redraw_prompt
from src.ai.image_client import ImageClient
from src.ai.image_exceptions import (ContentInspectionError,
                                     ImageGenerationError,
                                     ImageProviderError)
from src.database.models import Image as ImageModel
from src.database.models import SceneImage
from src.services.image import ImageContentError as ImageContentError
from src.services.image import ImageProviderServiceError as ImageProviderServiceError
from src.services.image import ImageServiceError as ImageServiceError
from src.services.image import scene_references
from src.services.image.character_service import CharacterImageService
from src.services.image.ownership import ImageWriteOrigin, StoredImage
from src.services.image.scene_service import SceneImageService
from src.services.image.scene_prefetch import DailyScene, PreparedScene
from src.services.image.scene_source import (
    SceneSourceGuard, SceneVersionConflict, saved_scene_state, scene_source,
)
from src.services.image_storage import ImageStorageService
from src.services.portrait_selection import selected_portrait
from src.game.story_origin import canonical_story_settings

from src.observability.diagnostics import emit_diagnostic

logger = logging.getLogger(__name__)

# C-05: 模块级线程池，替代裸线程使用
_image_thread_pool: Optional[ThreadPoolExecutor] = ThreadPoolExecutor(
    max_workers=10, thread_name_prefix="image-gen"
)


def get_image_thread_pool() -> ThreadPoolExecutor:
    """获取共享的图片生成线程池"""
    global _image_thread_pool
    if _image_thread_pool is None:
        _image_thread_pool = ThreadPoolExecutor(max_workers=10, thread_name_prefix="image-gen")
    return _image_thread_pool


def shutdown_image_thread_pool(wait: bool = True) -> None:
    """关闭线程池（用于应用退出时清理）。"""
    global _image_thread_pool
    if _image_thread_pool is not None:
        _image_thread_pool.shutdown(wait=wait)
        _image_thread_pool = None


class SceneRedrawConflict(ImageServiceError):
    """Another redraw already replaced the image that this request edited."""


class ImageService:
    """图像生成调度服务

    整合各个子服务，提供统一的图像生成接口。
    """

    def __init__(
        self,
        db: Session,
        image_client: Optional[ImageClient] = None,
        storage_service: Optional[ImageStorageService] = None,
    ):
        """
        初始化图像服务

        Args:
            db: 数据库会话
            image_client: 图像生成客户端
            storage_service: 存储服务
        """
        self.db = db
        self.image_client = image_client or ImageClient()
        self.storage_service = storage_service or ImageStorageService()

        # 初始化子服务
        self._character_service = CharacterImageService(
            db=db,
            image_client=self.image_client,
            storage_service=self.storage_service,
        )
        self._scene_service = SceneImageService(
            db=db,
            image_client=self.image_client,
            storage_service=self.storage_service,
        )

    # ==================== 人物图片方法 ====================

    def generate_character_candidate(
        self, *, game_id: int, name: str, description: str, era: str,
        character_settings: Dict[str, Any], direction: str, batch_id: int,
        slot_index: int,
    ) -> ImageModel:
        """Generate one inactive protagonist candidate for the batch worker."""
        return self._character_service.generate_character_candidate(
            game_id=game_id, name=name, description=description, era=era,
            character_settings=character_settings, direction=direction,
            batch_id=batch_id, slot_index=slot_index,
        )

    def generate_character_image(
        self,
        game_id: int,
        name: str,
        description: str,
        era: str = "现代",
        entity_key: Optional[str] = None,
        style_hint: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        num_images: int = 1,
        feedback: Optional[str] = None,
        reference_image_url: Optional[str] = None,
        keep_old_active: bool = False,
        defer_activation: bool = False,
    ) -> List[ImageModel]:
        """生成人物全身像图片"""
        return self._character_service.generate_character_image(
            game_id=game_id,
            name=name,
            description=description,
            era=era,
            entity_key=entity_key,
            style_hint=style_hint,
            metadata=metadata,
            num_images=num_images,
            feedback=feedback,
            reference_image_url=reference_image_url,
            keep_old_active=keep_old_active,
            candidate_only=defer_activation,
        )

    def regenerate_image(
        self,
        image_id: int,
        feedback: Optional[str] = None,
        new_description: Optional[str] = None,
        defer_activation: bool = False,
        expected_origin: Optional[ImageWriteOrigin] = None,
        *,
        era_override: Optional[str] = None,
    ) -> List[ImageModel]:
        """重新生成图片（保持人物一致性）"""
        return self._character_service.regenerate_image(
            image_id=image_id,
            feedback=feedback,
            new_description=new_description,
            defer_activation=defer_activation,
            expected_origin=expected_origin,
            build_description_func=self._build_description_from_settings,
            extract_era_func=(
                (lambda _: era_override) if era_override else self._extract_era_from_settings
            ),
        )

    def regenerate_fresh_image(
        self,
        image_id: int,
        use_deepseek_prompt: bool = True,
        defer_activation: bool = False,
        expected_origin: Optional[ImageWriteOrigin] = None,
    ) -> List[ImageModel]:
        """完全重新生成图片（抛弃历史修改）"""
        return self._character_service.regenerate_fresh_image(
            image_id=image_id,
            use_deepseek_prompt=use_deepseek_prompt,
            defer_activation=defer_activation,
            expected_origin=expected_origin,
            build_description_func=self._build_description_from_settings,
            extract_era_func=self._extract_era_from_settings,
        )

    def delete_image_files(self, images: Sequence[Union[ImageModel, StoredImage]]) -> None:
        """Remove files only after their database images have been deactivated."""
        self._character_service._delete_image_files(images)

    # ==================== 场景插画方法 ====================

    def prepare_daily_scene(self, scene: DailyScene) -> Optional[PreparedScene]:
        """Stage the render only for its exact portrait, cast and location references."""
        snapshot: Optional[scene_references.ReferenceSnapshot] = None

        def remember(used: scene_references.ReferenceSnapshot) -> None:
            nonlocal snapshot
            snapshot = used

        portrait = selected_portrait(self.db, scene.game_id)
        portrait_id = int(portrait.image_id) if portrait is not None else None
        reference, loaded_id = self._get_player_image_base64(scene.game_id, portrait_id)
        if loaded_id != portrait_id:
            return None
        try:
            rendered = self._scene_service.render_round_scene(
                game_id=scene.game_id, story_text=scene.story_text,
                character_settings=scene.character_settings, player_name=scene.player_name,
                player_image_id=portrait_id, week=scene.day_index // 7,
                get_player_image_func=lambda *_: (reference, loaded_id),
                speculative=True, remember=remember, story_date=scene.story_date, round_number=scene.day_index,
            )
        except (ContentInspectionError, ImageContentError):
            return PreparedScene(portrait_id, None, references=snapshot)
        except ImageProviderError as exc:
            if exc.code != "image_quality_rejected":
                raise
            return PreparedScene(portrait_id, None, exc.public_message, snapshot)
        return PreparedScene(portrait_id, rendered, references=snapshot)

    def generate_round_scene_image(
        self,
        game_id: int,
        round_number: int,
        story_text: str,
        character_settings: Dict[str, Any],
        player_name: str,
        player_image_id: Optional[int] = None,
        stage: str = "result",
        week: Optional[int] = None,
        story_date: Optional[str] = None,
        day_index: Optional[int] = None,
        source_key: Optional[str] = None,
        guard: Optional[SceneSourceGuard] = None,
    ):
        """自动生成每轮场景插画"""
        return self._scene_service.generate_round_scene_image(
            game_id=game_id,
            round_number=round_number,
            story_text=story_text,
            character_settings=character_settings,
            player_name=player_name,
            player_image_id=player_image_id,
            stage=stage,
            week=week,
            story_date=story_date,
            day_index=day_index,
            source_key=source_key,
            guard=guard,
            get_week_func=lambda: self._get_current_week_from_db(game_id),
            get_player_image_func=self._get_player_image_base64,
        )

    def generate_opening_illustration(
        self,
        game_id: int,
        story_text: str,
        character_settings: Dict[str, Any],
        player_name: str,
        player_image_id: Optional[int] = None,
    ) -> ImageModel:
        """生成开场故事插画"""
        return self._scene_service.generate_opening_illustration(
            game_id=game_id,
            story_text=story_text,
            character_settings=character_settings,
            player_name=player_name,
            player_image_id=player_image_id,
            get_player_image_func=self._get_player_image_base64,
        )

    def regenerate_opening_illustration(
        self,
        game_id: int,
        story_text: str,
        character_settings: Dict[str, Any],
        player_name: str,
        player_image_id: Optional[int],
        user_prompt: str,
        current_illustration_id: int,
    ) -> ImageModel:
        """基于用户输入重新生成开场故事插画"""
        return self._scene_service.regenerate_opening_illustration(
            game_id=game_id,
            story_text=story_text,
            character_settings=character_settings,
            player_name=player_name,
            player_image_id=player_image_id,
            user_prompt=user_prompt,
            current_illustration_id=current_illustration_id,
            get_image_data_func=self.get_image_data,
            get_player_image_func=self._get_player_image_base64,
        )

    def regenerate_round_scene_image(
        self,
        game_id: int,
        round_number: int,
        story_text: str,
        character_settings: Dict[str, Any],
        player_name: str,
        user_prompt: str,
        current_scene_id: int,
        player_image_id: Optional[int] = None,
        guard: Optional[SceneSourceGuard] = None,
        day_index: Optional[int] = None,
        story_date: Optional[str] = None,
    ) -> SceneImage:
        """基于用户输入重新生成每轮场景插画"""
        from datetime import datetime

        logger.info(f"Regenerating round {round_number} scene for game {game_id}")
        logger.debug(f"User prompt: {user_prompt[:100]}...")

        # A stale redraw must not create an unrelated scene in the current week.
        selected = self.db.query(SceneImage).filter(
            SceneImage.scene_id == current_scene_id,
            SceneImage.game_id == game_id,
            SceneImage.round_number == round_number,
        )
        current_scene = selected.populate_existing().first()
        if current_scene is None:
            raise ValueError("场景插画已变更，请刷新后重试")
        week = int(current_scene.week)
        source = scene_source(saved_scene_state(self.db, game_id), week, round_number)
        if guard is not None:
            source = guard(week, round_number, source)
        if source.day_index is not None and (
            day_index not in (None, source.day_index)
            or story_date not in (None, source.story_date)
        ):
            raise SceneRedrawConflict("场景插画已变更，请刷新后重试")
        # A failed deletion can leave the replacement with the same scene_id. An old
        # client must not redraw that newer image using a request for the prior prose.
        stage = str(current_scene.stage)
        stale_text = not source.accepts_text(story_text, stage, redraw=True)
        if not source.includes(current_scene) or stale_text:
            raise SceneRedrawConflict("场景插画已变更，请刷新后重试")
        # Each render gets a unique path. Capture the version before the provider call.
        old_source_key = current_scene.source_key
        old_storage_path = current_scene.storage_path
        old_storage_type = current_scene.storage_type
        story_date = source.story_date or self._scene_date(current_scene)

        db_character_settings, db_player_name = self._get_character_settings_from_db(game_id)
        effective_player_name = db_player_name or player_name

        try:
            # The displayed quote is authoritative even beyond the analyzer's input window.
            scene_desc = str(current_scene.scene_description or "")
            if not scene_desc.strip():
                # Legacy images may have no saved quote at all.
                scene_desc, _ = self.image_client.analyze_story_for_illustration(
                    story_text=(source.story_text or story_text)[:2000],
                    character_info=self._build_char_info(
                        db_character_settings or character_settings, effective_player_name
                    ),
                )

            reference_url = None
            referenced_image_ids = []

            try:
                image_data = self.storage_service.get_image_data(
                    str(current_scene.storage_path),  # type: ignore[arg-type]
                    str(current_scene.storage_type) if current_scene.storage_type else None,  # type: ignore[arg-type]
                )
                if image_data:
                    import base64

                    ext = current_scene.storage_path.rsplit(".", 1)[-1].lower()
                    mime_type = "image/png" if ext == "png" else "image/jpeg"
                    base64_data = base64.b64encode(image_data).decode("utf-8")
                    reference_url = f"data:{mime_type};base64,{base64_data}"
                    referenced_image_ids.append(current_scene_id)
                    logger.info(
                        f"Using current scene as reference (base64, {len(image_data)} bytes)"
                    )
            except (OSError, IOError) as e:
                logger.warning(f"IO error getting current scene: {e}")
            except Exception as e:
                logger.exception(f"Unexpected error getting current scene: {e}")

            combined_prompt = scene_redraw_prompt(
                scene_desc, user_prompt, story_date, has_scene_reference=bool(reference_url)
            )
            if not reference_url and not story_date:
                era = scene_era_label(db_character_settings or character_settings)
                if era:
                    combined_prompt += f"\n时代背景：{era[:80]}"
            if scene_references.uses_h3(self.image_client):
                refs = scene_references.collect(
                    self.db, self.storage_service, game_id, scene_desc, effective_player_name,
                    base=reference_url, slot=(week, round_number),
                    portrait=self._get_player_image_base64(game_id, player_image_id),
                )
                image_data, combined_prompt = scene_references.draw(
                    self.image_client, refs, combined_prompt, {"prompt_optimizer": False},
                )
                referenced_image_ids = refs.ids
            else:
                if not reference_url and player_image_id:
                    reference_url, img_id = self._get_player_image_base64(game_id, player_image_id)
                    if reference_url and img_id:
                        referenced_image_ids.append(img_id)

                if reference_url:
                    results = self.image_client.edit_image(
                        reference_image=reference_url,
                        prompt=combined_prompt,
                        size="1664*928",
                        num_images=1,
                        extra_params={"prompt_optimizer": False},
                    )

                    if results:
                        image_data, _ = results[0]
                    else:
                        raise ImageGenerationError("Failed to generate scene image with reference")
                else:
                    image_data, _ = self.image_client.generate_image(
                        prompt=combined_prompt,
                        size="1664*928",
                        extra_params={"prompt_optimizer": False},
                    )

            storage_path, storage_type = self.storage_service.save_image(
                image_data=image_data,
                game_id=game_id,
                image_type="round_scene",
                entity_name=f"{effective_player_name}_round_{round_number}",
                week=int(current_scene.week),  # type: ignore[arg-type]
                round_number=round_number,
                stage=str(current_scene.stage) if current_scene.stage else None,
            )

            try:
                latest = scene_source(
                    saved_scene_state(self.db, game_id, lock=True), week, round_number
                )
                if guard is not None:
                    latest = guard(week, round_number, latest)
                if latest.key_for(stage) != source.key_for(stage) or not latest.includes(current_scene):
                    raise SceneRedrawConflict("场景插画已变更，请刷新后重试")
                replaced = selected.filter(
                    SceneImage.source_key == old_source_key,
                    SceneImage.storage_path == old_storage_path,
                    SceneImage.storage_type == old_storage_type,
                ).update(
                    {
                        "scene_description": scene_desc,
                        "source_key": source.key_for(stage),
                        "final_prompt": combined_prompt,
                        "storage_path": storage_path,
                        "storage_type": storage_type,
                        "referenced_images": referenced_image_ids,
                        "importance_score": "high",
                        "created_at": datetime.utcnow(),
                    },
                    synchronize_session=False,
                )
                if replaced != 1:
                    raise SceneRedrawConflict("场景插画已变更，请刷新后重试")
                self.db.commit()
            except Exception:
                self.db.rollback()
                if (old_storage_path, old_storage_type) != (storage_path, storage_type):
                    # A lost commit acknowledgement can leave the new file live.
                    # If the DB is unavailable, keep the file rather than risk deleting it.
                    try:
                        published = selected.filter(SceneImage.storage_path == storage_path).first()
                        if published is None:
                            self.storage_service.delete_image(storage_path, storage_type)
                    except Exception:
                        logger.warning("Could not clean up unpublished scene file", exc_info=True)
                raise
            self.db.refresh(current_scene)

            # Keep the original file until the new reference is committed.
            if old_storage_path and (old_storage_path, old_storage_type) != (storage_path, storage_type):
                try:
                    self.storage_service.delete_image(
                        str(old_storage_path), str(old_storage_type) if old_storage_type else None,
                    )
                except Exception:
                    logger.warning("Could not remove the previous scene file", exc_info=True)
            return current_scene

        except (SceneRedrawConflict, SceneVersionConflict):
            raise
        except ContentInspectionError as e:
            logger.warning(f"Content inspection failed for round scene: {e}")
            raise ImageContentError(str(e), e.original_prompt)
        except ImageProviderError as e:
            self.db.rollback()
            raise ImageProviderServiceError.from_provider(e) from e
        except ImageGenerationError as e:
            logger.error(f"Image generation failed: {e}")
            raise ImageServiceError(f"场景插画重新生成失败: {e}")
        except (ValueError, TypeError, KeyError) as e:
            logger.warning(f"Invalid data in regenerate_round_scene_image: {e}")
            self.db.rollback()
            raise ImageServiceError(f"重新生成场景插画失败（数据错误）: {e}")
        except Exception as e:
            logger.exception(f"Unexpected error in regenerate_round_scene_image: {e}")
            self.db.rollback()
            raise ImageServiceError(f"重新生成场景插画失败: {e}")

    def _scene_date(self, scene: SceneImage) -> Optional[str]:
        """Undated legacy illustrations may only inherit a matching calendar entry."""
        if scene.story_date:
            return str(scene.story_date)

        from src.database.models import Game, GameState

        latest = (
            self.db.query(GameState).filter(GameState.game_id == scene.game_id)
            .order_by(GameState.state_id.desc()).first()
        )
        if latest and latest.state_json:
            state = latest.state_json
        else:
            game = self.db.query(Game).filter(Game.game_id == scene.game_id).first()
            state = game.initial_state if game else None
        if not isinstance(state, dict):
            return None

        slot = (scene.week, scene.round_number)
        for day in state.get("day_history") or []:
            if not isinstance(day, dict) or not isinstance(day.get("day_index"), int):
                continue
            index = day["day_index"]
            coords = (day.get("legacy_week"), day.get("legacy_round"))
            if None in coords:
                coords = (index // 7, index)
            if coords == slot:
                return day.get("story_date")
        timeline = state.get("timeline")
        if isinstance(timeline, dict) and timeline.get("version") == 2:
            index = timeline.get("day_index")
            if isinstance(index, int) and (index // 7, index) == slot:
                return timeline.get("current_date")
        return None

    # ==================== 查询方法 ====================

    def get_image(self, image_id: int) -> Optional[ImageModel]:
        """获取图片记录"""
        return self.db.query(ImageModel).filter(ImageModel.image_id == image_id).first()

    def get_active_image(
        self,
        game_id: int,
        image_type: str,
        entity_name: str,
    ) -> Optional[ImageModel]:
        """获取活跃的图片记录"""
        return (
            self.db.query(ImageModel)
            .filter(
                ImageModel.game_id == game_id,
                ImageModel.image_type == image_type,
                ImageModel.entity_name == entity_name,
                ImageModel.is_active == True,  # noqa: E712
            )
            .order_by(ImageModel.version.desc())
            .first()
        )

    def get_all_images_for_game(
        self,
        game_id: int,
        image_type: Optional[str] = None,
    ) -> List[ImageModel]:
        """获取游戏的所有图片"""
        query = self.db.query(ImageModel).filter(
            ImageModel.game_id == game_id,
            ImageModel.is_active == True,  # noqa: E712
        )

        if image_type:
            query = query.filter(ImageModel.image_type == image_type)

        return query.all()

    def get_image_url(self, image_model: ImageModel) -> str:
        """获取图片访问URL"""
        return self.storage_service.get_image_url(
            str(image_model.storage_path),  # type: ignore[arg-type]
            str(image_model.storage_type) if image_model.storage_type else None,  # type: ignore[arg-type]
        )

    def get_image_data(self, image_model: ImageModel) -> bytes:
        """获取图片二进制数据"""
        return self.storage_service.get_image_data(
            str(image_model.storage_path),  # type: ignore[arg-type]
            str(image_model.storage_type) if image_model.storage_type else None,  # type: ignore[arg-type]
        )

    # ==================== 简单生成方法 ====================

    def generate_location_image(
        self,
        game_id: int,
        name: str,
        description: str,
        era: str = "现代",
        metadata: Optional[Dict[str, Any]] = None,
        *,
        defer_activation: bool = False,
    ) -> ImageModel:
        """生成地点图片"""
        logger.info(f"Generating location image: {name} for game {game_id}")

        try:
            image_data, prompt = self.image_client.generate_location_image(
                name=name,
                description=description,
                era=era,
            )

            storage_path, storage_type = self.storage_service.save_image(
                image_data=image_data,
                game_id=game_id,
                image_type="location",
                entity_name=name,
            )

            image_model = ImageModel(
                game_id=game_id,
                image_type="location",
                entity_name=name,
                entity_key=f"location_{name}",
                prompt_text=prompt,
                storage_path=storage_path,
                storage_type=storage_type,
                metadata_json=metadata,
                is_active=not defer_activation,
            )

            self.db.add(image_model)
            self.db.flush()
            asset = StoredImage.capture(image_model)
            self.db.commit()
            if asset.reload(self.db) is None:
                raise ImageServiceError("图片已变更，请刷新后重试")

            return image_model

        except ImageProviderError as e:
            self.db.rollback()
            raise ImageProviderServiceError.from_provider(e) from e
        except (ValueError, TypeError, KeyError) as e:
            logger.warning(f"Invalid data in generate_location_image: {e}")
            self.db.rollback()
            raise ImageServiceError(f"生成地点图片失败（数据错误）: {e}")
        except Exception as e:
            logger.exception(f"Failed to generate location image: {e}")
            self.db.rollback()
            raise ImageServiceError(f"生成地点图片失败: {e}")

    def generate_item_image(
        self,
        game_id: int,
        name: str,
        description: str,
        era: str = "现代",
        metadata: Optional[Dict[str, Any]] = None,
        *,
        defer_activation: bool = False,
    ) -> ImageModel:
        """生成物品图片"""
        logger.info(f"Generating item image: {name} for game {game_id}")

        try:
            image_data, prompt = self.image_client.generate_item_image(
                name=name,
                description=description,
                era=era,
            )

            storage_path, storage_type = self.storage_service.save_image(
                image_data=image_data,
                game_id=game_id,
                image_type="item",
                entity_name=name,
            )

            image_model = ImageModel(
                game_id=game_id,
                image_type="item",
                entity_name=name,
                entity_key=f"item_{name}",
                prompt_text=prompt,
                storage_path=storage_path,
                storage_type=storage_type,
                metadata_json=metadata,
                is_active=not defer_activation,
            )

            self.db.add(image_model)
            self.db.flush()
            asset = StoredImage.capture(image_model)
            self.db.commit()
            if asset.reload(self.db) is None:
                raise ImageServiceError("图片已变更，请刷新后重试")

            return image_model

        except ImageProviderError as e:
            self.db.rollback()
            raise ImageProviderServiceError.from_provider(e) from e
        except (ValueError, TypeError, KeyError) as e:
            logger.warning(f"Invalid data in generate_item_image: {e}")
            self.db.rollback()
            raise ImageServiceError(f"生成物品图片失败（数据错误）: {e}")
        except Exception as e:
            logger.exception(f"Failed to generate item image: {e}")
            self.db.rollback()
            raise ImageServiceError(f"生成物品图片失败: {e}")

    # ==================== 辅助方法 ====================

    def _extract_description_from_prompt(self, prompt: str) -> str:
        """从prompt中提取描述"""
        if "人物描述：" in prompt:
            start = prompt.find("人物描述：") + 5
            end = prompt.find("。", start)
            if end > start:
                return prompt[start:end]
        return prompt

    def _extract_era_from_metadata(self, metadata: Optional[Dict[str, Any]]) -> str:
        """从元数据中提取时代"""
        if metadata and "era" in metadata:
            return metadata["era"]  # type: ignore[no-any-return]
        return "现代"

    def _build_description_from_settings(self, char_settings: Dict[str, Any]) -> str:
        """从角色设定构建人物描述"""
        char_settings = canonical_story_settings(char_settings)
        parts = []

        age = char_settings.get("age")
        if age:
            if isinstance(age, dict):
                if age.get("age"):
                    parts.append(f"{age['age']}岁")
                elif age.get("age_range"):
                    parts.append(str(age["age_range"]))
            elif isinstance(age, (int, float)):
                parts.append(f"{age}岁")

        gender = char_settings.get("gender")
        if gender:
            if isinstance(gender, dict) and gender.get("gender"):
                parts.append(str(gender["gender"]))
            elif isinstance(gender, str):
                parts.append(gender)

        world = char_settings.get("world")
        if world and isinstance(world, dict):
            if world.get("cultural_context"):
                parts.append(str(world["cultural_context"]))
            if world.get("special_features"):
                parts.append(str(world["special_features"]))

        return "，".join(parts) if parts else "一个普通人"

    def _extract_era_from_settings(self, char_settings: Dict[str, Any]) -> Optional[str]:
        """从角色设定中提取时代名称"""
        char_settings = canonical_story_settings(char_settings)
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

    def _get_current_week_from_db(self, game_id: int) -> int:
        """从数据库获取游戏当前的周数"""
        from src.database.models import Game, GameState

        try:
            game_state = (
                self.db.query(GameState)
                .filter(GameState.game_id == game_id)
                .order_by(GameState.state_id.desc())
                .first()
            )

            if game_state and game_state.state_json:
                week = game_state.state_json.get("week")
                if week is not None:
                    return week  # type: ignore[no-any-return]

            game = self.db.query(Game).filter(Game.game_id == game_id).first()
            if game and game.initial_state:
                week = game.initial_state.get("week")
                if week is not None:
                    return week  # type: ignore[no-any-return]
        except (ValueError, TypeError, KeyError) as e:
            logger.warning(f"Invalid data getting current week from database: {e}")
        except Exception as e:
            logger.exception(f"Unexpected error getting current week from database: {e}")

        return 0

    def _build_char_info(
        self, character_settings: Dict[str, Any], player_name: str
    ) -> Dict[str, Any]:
        """构建角色信息字典"""
        character_settings = canonical_story_settings(character_settings)
        char_info = {
            "name": player_name,
            "era": self._extract_era_from_settings(character_settings) or "现代",
        }

        gender = character_settings.get("gender")
        if gender:
            if isinstance(gender, dict):
                char_info["gender"] = gender.get("gender", "")
            elif isinstance(gender, str):
                char_info["gender"] = gender

        age = character_settings.get("age")
        if age:
            if isinstance(age, dict):
                char_info["age"] = age.get("age", "")
            elif isinstance(age, (int, float)):
                char_info["age"] = str(age)

        return char_info

    def _get_player_image_base64(self, game_id: int, player_image_id: Optional[int]) -> tuple:
        """获取玩家形象的 Base64 编码"""
        import base64

        player_image = None
        if player_image_id:
            player_image = (
                self.db.query(ImageModel)
                .filter(
                    ImageModel.image_id == player_image_id,
                    ImageModel.game_id == game_id,
                    ImageModel.image_type == "character",
                    ImageModel.entity_key == "player_main",
                    ImageModel.is_active.is_(True),
                )
                .first()
            )
            if not player_image:
                logger.warning(
                    f"player_image_id={player_image_id} does not belong to game_id={game_id}"
                )

        if not player_image:
            player_image = selected_portrait(self.db, game_id)
            if player_image:
                logger.info(f"Using selected player image: {player_image.image_id}")

        if player_image:
            try:
                image_data = self.get_image_data(player_image)
                # ★ 压缩参考图片：图生图 API 不需要高分辨率，
                # 过大的 base64 会导致上传超时（如 2.3MB PNG → ~3MB base64）
                image_data = self._compress_reference_image(image_data)
                base64_data = base64.b64encode(image_data).decode("utf-8")
                return f"data:image/jpeg;base64,{base64_data}", player_image.image_id
            except (OSError, IOError) as e:
                logger.warning(f"IO error getting player image: {e}")
                emit_diagnostic("image_reference_fallback", phase="reference", outcome="fallback",
                                error=e, game_id=game_id, asset_id=player_image.image_id,
                                used_fallback=True, reason="reference_unavailable")
            except Exception as e:
                logger.exception(f"Unexpected error getting player image: {e}")
                emit_diagnostic("image_reference_fallback", phase="reference", outcome="fallback",
                                error=e, game_id=game_id, asset_id=player_image.image_id,
                                used_fallback=True, reason="reference_unavailable")

        return None, None

    def _compress_reference_image(
        self, image_data: bytes, max_dimension: int = 512, quality: int = 85
    ) -> bytes:
        """压缩参考图片，减小图生图 API 的 base64 payload 大小。

        Args:
            image_data: 原始图片二进制数据
            max_dimension: 最长边限制（默认 512px，图生图 API 足够）
            quality: JPEG 质量

        Returns:
            压缩后的 JPEG 二进制数据
        """
        try:
            import io

            from PIL import Image

            img: Image.Image = Image.open(io.BytesIO(image_data))
            opened_img = img

            # 如果图片尺寸超过限制，等比缩放
            width, height = img.size
            if max(width, height) > max_dimension:
                ratio = max_dimension / max(width, height)
                new_size = (int(width * ratio), int(height * ratio))
                img = img.resize(new_size, Image.Resampling.LANCZOS)

            # 转为 RGB（去除透明通道）并保存为 JPEG
            if img.mode in ("RGBA", "P"):
                img = img.convert("RGB")

            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            compressed = buf.getvalue()
            opened_img.close()

            original_kb = len(image_data) / 1024
            compressed_kb = len(compressed) / 1024
            reduction = (1 - len(compressed) / len(image_data)) * 100 if image_data else 0
            logger.info(
                f"[ImageService] Compressed reference image: "
                f"{original_kb:.1f}KB → {compressed_kb:.1f}KB ({reduction:.0f}% reduction)"
            )

            return compressed

        except Exception as e:
            logger.warning(f"[ImageService] Image compression failed, using original: {e}")
            return image_data

    def _get_character_settings_from_db(self, game_id: int) -> tuple:
        """从数据库获取角色设定"""
        from src.database.models import Game, GameState

        db_character_settings = None
        db_player_name = None

        try:
            game_state = (
                self.db.query(GameState)
                .filter(GameState.game_id == game_id)
                .order_by(GameState.state_id.desc())
                .first()
            )

            if game_state and game_state.state_json:
                db_character_settings = game_state.state_json.get("character_settings")
                db_player_name = game_state.state_json.get("player_name")
                logger.info(
                    f"Loaded character_settings from GameState (state_id={game_state.state_id})"
                )

            if not db_character_settings:
                game = self.db.query(Game).filter(Game.game_id == game_id).first()
                if game and game.initial_state:
                    db_character_settings = game.initial_state.get("character_settings")
                    db_player_name = game.initial_state.get("player_name")
                    logger.info(
                        f"Loaded character_settings from Game.initial_state (game_id={game_id})"
                    )
        except (ValueError, TypeError, KeyError) as e:
            logger.warning(f"Invalid data loading character_settings from database: {e}")
        except Exception as e:
            logger.exception(f"Unexpected error loading character_settings from database: {e}")

        return db_character_settings, db_player_name

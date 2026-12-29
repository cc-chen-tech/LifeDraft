"""收集系统API路由 - 人物和物品收集"""

import asyncio
import logging
from contextlib import contextmanager, nullcontext
from typing import Any, Dict, Iterator, List, Optional, Union

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from sqlalchemy.exc import TimeoutError as PoolTimeout

from src.api.deps import get_current_user_optional, require_session, story_action_loop
from src.api.routers.image_failures import image_failure_http_exception
from src.api.schemas import (AddEntitiesRequest, CollectionImageStatus, CollectionResponse,
                             CreateCollectionEntityRequest, CreateItemRequest,
                             MessageResponse,
                             RegenerateCharacterImageRequest,
                             RegenerateItemImageRequest)
from src.api.services.collection_edits import collection_edit, entry_still_deleted
from src.api.services.generation_snapshot import STALE
from src.api.services.session_service import SessionPoolTimeout, session_service
from src.database.models import SessionLocal
from src.game.state import PlayerState
from src.observability.request_context import resolve_operation_id
from src.services.collection_image_jobs import ImageCommand, Submission, image_status, pending_images, submit_image
from src.services.image.ownership import ImageWriteConflict
from src.services.collection_service import (CollectionService,
                                             EntityNotFoundError,
                                             ImageGenerationError,
                                             PermissionDeniedError)
from src.services.image_service import (ImageContentError,
                                        ImageProviderServiceError,
                                        ImageServiceError)
from src.services.item_extraction_service import ItemExtractionService
from src.services.landmark_extraction_service import LandmarkExtractionService

logger = logging.getLogger(__name__)
router = APIRouter()
_BRANCH = "X-Story-Source-Branch"


def _require_user(user_id: Optional[int]) -> int:
    """验证用户已登录。"""
    if not user_id:
        raise HTTPException(status_code=401, detail="未登录")
    return user_id


def _stale_collection() -> HTTPException:
    return HTTPException(409, {"code": "stale_collection_source", "message": "存档已更新，请重新载入游戏后查看收集。"})


def _get_player_state(game_id: int, user_id: int, request: Optional[Request] = None) -> tuple:  # type: ignore
    """A legacy collection request may only address the original story."""
    try:
        if request is not None and _BRANCH in request.headers:
            session = require_session(game_id, user_id, story_request=request)
            owner, source = story_action_loop(session, request)
        else:
            # Check the database too: an older worker may still own the
            # original loop after another worker has confirmed a rewind.
            source = "original"
            session = session_service.get_or_restore(game_id, user_id, source_branch=source)
            owner = session.game_loop
    except HTTPException as exc:
        if exc.status_code == 409 and exc.detail == STALE:
            raise _stale_collection() from exc
        raise
    player_state = owner.get_state()
    if not player_state:
        raise HTTPException(status_code=400, detail="游戏状态不存在")
    if (session.retired is True or session.game_loop is not owner
            or (player_state.save_branch or "original") != source):
        raise _stale_collection()
    return session, player_state


@contextmanager
def _locked_collection(game_id: int, user_id: int, request: Request) -> Iterator[PlayerState]:
    """Share the chapter/enrichment commit lock without holding it during model I/O."""
    session, state = _get_player_state(game_id, user_id, request)
    loop = session.game_loop
    with getattr(loop, "_daily_mutation_lock", None) or nullcontext():
        if (getattr(session, "retired", False) is True or session.game_loop is not loop
                or loop.get_state() is not state):
            raise HTTPException(status_code=409, detail="存档已变更，请重新打开收集")
        yield state


def _cleanup_deleted_entity_images(
    db: Any, service: CollectionService, game_id: int, user_id: int,
    branch: Optional[str], kind: str, name: str,
) -> None:
    """Clean images only after the state save succeeds. A replacement owns its images."""
    try:
        if entry_still_deleted(db, game_id, user_id, branch, kind + "s", name):
            service._delete_entity_image_records(game_id, kind, name)
    except Exception as exc:
        logger.warning("Collection cleanup failed: %s", type(exc).__name__)


def _build_entity_recognition_history(player_state: Any) -> List[Dict[str, Any]]:
    """构建实体识别输入，包含当前未选择但已展示的故事。"""
    from src.services.entity_recognition_history import (
        build_entity_recognition_history,
    )

    return build_entity_recognition_history(player_state)


def _extract_named_entities_from_settings(values: Any) -> List[str]:
    """Extract explicit entity names from structured character settings."""
    names: List[str] = []
    if isinstance(values, dict):
        if any(key in values for key in ("name", "person_name", "character_name")):
            values = [values]
        else:
            values = [
                value if isinstance(value, dict) and value.get("name") else key
                for key, value in values.items()
            ]
    if not isinstance(values, list):
        return names

    for value in values:
        if isinstance(value, str):
            name = value.strip()
        elif isinstance(value, dict):
            name = str(
                value.get("name")
                or value.get("person_name")
                or value.get("character_name")
                or ""
            ).strip()
        else:
            name = ""
        if name and name not in names:
            names.append(name)
    return names


def _extend_unique_names(names: List[str], candidates: Any) -> None:
    """Append non-empty candidate names while preserving first-seen order."""
    for name in _extract_named_entities_from_settings(candidates):
        if name and name not in names:
            names.append(name)


def _extend_relationship_effect_names(names: List[str], effects: Any) -> None:
    if not isinstance(effects, dict):
        return
    relationships = effects.get("relationships")
    if not isinstance(relationships, dict):
        return
    for name in relationships.keys():
        clean_name = str(name).strip()
        if clean_name and clean_name not in names:
            names.append(clean_name)


def _build_eligible_recognition_characters(player_state: Any) -> List[str]:
    """Characters eligible for smart recognition based on relationship metadata."""
    character_settings = getattr(player_state, "character_settings", None) or {}
    if not isinstance(character_settings, dict):
        character_settings = {}

    relationships = character_settings.get("relationships") or {}
    family = character_settings.get("family") or {}

    eligible: List[str] = []
    if isinstance(relationships, list):
        _extend_unique_names(eligible, relationships)
    elif isinstance(relationships, dict):
        _extend_unique_names(eligible, relationships.get("key_people"))
        _extend_unique_names(eligible, relationships.get("important_people"))
    if isinstance(family, dict):
        _extend_unique_names(eligible, family.get("family_members"))

    relationship_scores = getattr(player_state, "relationships", None)
    if isinstance(relationship_scores, dict):
        for name in relationship_scores.keys():
            clean_name = str(name).strip()
            if clean_name and clean_name not in eligible:
                eligible.append(clean_name)

    from src.services.entity_recognition_history import build_entity_recognition_history

    for entry in build_entity_recognition_history(player_state):
        if isinstance(entry, dict):
            _extend_relationship_effect_names(eligible, entry.get("effects"))

    current_event_data = getattr(player_state, "current_event_data", None) or {}
    if isinstance(current_event_data, dict):
        for option in current_event_data.get("options") or []:
            if isinstance(option, dict):
                _extend_relationship_effect_names(eligible, option.get("effects"))

    for storyline in getattr(player_state, "pending_storylines", None) or []:
        if isinstance(storyline, dict):
            _extend_unique_names(eligible, storyline.get("related_characters"))

    for seed in getattr(player_state, "foreshadowing_seeds", None) or []:
        if isinstance(seed, dict):
            _extend_unique_names(eligible, seed.get("related_characters"))

    for habit in getattr(player_state, "character_habits", None) or []:
        if isinstance(habit, dict):
            _extend_unique_names(eligible, [habit.get("character")])

    character_arc_state = getattr(player_state, "character_arc_state", None)
    if isinstance(character_arc_state, dict):
        _extend_unique_names(eligible, list(character_arc_state.keys()))

    for world_event in getattr(player_state, "world_breathing_events", None) or []:
        if isinstance(world_event, dict):
            _extend_unique_names(eligible, world_event.get("affected_npcs"))

    player_name = getattr(player_state, "player_name", "") or character_settings.get(
        "player_name", ""
    )
    return [name for name in dict.fromkeys(eligible) if name and name != player_name]


# ==================== 获取收集数据 ====================


@router.get("/{game_id}", response_model=CollectionResponse)
def get_collection(  # type: ignore
    game_id: int, story_request: Request,
    user_id: Optional[int] = Depends(get_current_user_optional),
):
    """获取游戏的收集数据（人物和物品）"""
    user_id = _require_user(user_id)
    with _locked_collection(game_id, user_id, story_request) as player_state:
        db = SessionLocal()
        try:
            service = CollectionService(db)
            # Read pending work first: a concurrent completion will appear in
            # the image list or be picked up by the returned job, never missed.
            pending = pending_images(db, game_id, user_id, player_state)
            result = service.get_collection(game_id, player_state)
            if pending:
                result.pending_images = pending
            return result
        finally:
            db.close()


@router.get("/{game_id}/details", response_model=CollectionResponse)
def get_collection_details(  # type: ignore
    game_id: int, story_request: Request,
    user_id: Optional[int] = Depends(get_current_user_optional),
):
    """获取游戏的收集数据 - 与 /{game_id} 相同，为兼容前端路径"""
    return get_collection(game_id, story_request, user_id)


# ==================== 生成图片 ====================


@router.get("/{game_id}/image-jobs/{job_id}", response_model=CollectionImageStatus)
def get_image_job(
    game_id: int, job_id: str, response: Response, story_request: Request,
    user_id: Optional[int] = Depends(get_current_user_optional),
) -> CollectionImageStatus:
    """查询本人存档下的收集图片任务。"""
    user_id = _require_user(user_id)
    response.headers["Cache-Control"] = "no-store"
    try:
        return _read_image_receipt(game_id, user_id, job_id, story_request)
    except (PoolTimeout, SessionPoolTimeout) as exc:
        # The job may have committed. A later GET must repeat ownership
        # and source checks without submitting another render.
        raise HTTPException(
            status_code=503,
            detail={"code": "image_receipt_busy"},
            headers={"Retry-After": "1", "Cache-Control": "no-store"},
        ) from exc
    except ImageWriteConflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except EntityNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))


def _read_image_receipt(
    game_id: int, user_id: int, job_id: str, request: Request,
) -> CollectionImageStatus:
    """Legacy synchronous responses and polling must belong to the same live view."""
    session, state = _get_player_state(game_id, user_id, request)
    loop = session.game_loop
    with SessionLocal() as db:
        CollectionService(db).verify_game_ownership(game_id, user_id)
        result = image_status(
            db, game_id, user_id, job_id, source_branch=request.headers.get(_BRANCH, "original")
        )
    # A preview changes ownership without changing the saved branch. Never
    # hold the connection or the session lock across the render or poll wait.
    with session.commit_lock:
        if (session.retired or session.preview is not None or session.game_loop is not loop
                or loop.get_state() is not state):
            raise _stale_collection()
        return result


_IMAGE_RESPONSES: dict[Union[int, str], dict[str, Any]] = {
    202: {"model": MessageResponse, "description": "已受理，使用 data.job_id 查询生成进度"}
}


def _image_options(
    prefer: str = Header("", description="发送 respond-async 立即获取任务编号"),
    x_operation_id: Optional[str] = Header(None, description="同一操作的唯一编号，可在断线后查询"),
) -> tuple[bool, str]:
    operation = resolve_operation_id(x_operation_id)
    if operation in {".", ".."}:
        operation = resolve_operation_id(None)
    return "respond-async" in prefer.lower(), operation


async def _image_request(
    command: ImageCommand, options: tuple[bool, str], response: Response, story_request: Request,
) -> MessageResponse:
    asynchronous, operation = options

    def submit() -> Submission:
        with _locked_collection(command.game_id, command.user_id, story_request) as state, SessionLocal() as db:
            return submit_image(db, command, operation, state)

    try:
        submission = await asyncio.to_thread(submit)
        if asynchronous:
            response.status_code = 202
            response.headers["Preference-Applied"] = "respond-async"
            return MessageResponse(message="已提交图片任务", data={"job_id": submission.job_id})

        # Cached clients still expect an image ID. Await the same protected job,
        # without occupying the event loop or cancelling it on a disconnect.
        if submission.completion is not None:
            failure = await asyncio.shield(asyncio.wrap_future(submission.completion))
            if failure:
                raise failure

        # A retry can join a job started by another request or process. It
        # has no local Future. Release the DB session between reads and let
        # image_status enforce the same interruption deadline as the new UI.
        def read_status() -> CollectionImageStatus:
            return _read_image_receipt(
                command.game_id, command.user_id, submission.job_id, story_request
            )

        result = await asyncio.to_thread(read_status)
        while result.status in {"queued", "running"}:
            await asyncio.sleep(0.5)
            result = await asyncio.to_thread(read_status)
        if result.status == "cancelled":
            raise ImageWriteConflict()
        if result.status != "succeeded" or not result.image_id:
            raise HTTPException(status_code=500, detail=result.error_message or "图片生成失败")
        return MessageResponse(message="图片生成成功", data={"image_id": result.image_id})
    except EntityNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionDeniedError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ImageWriteConflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ImageProviderServiceError as e:
        raise image_failure_http_exception(e)
    except ImageContentError:
        raise HTTPException(status_code=400, detail="生成图片时触发了内容安全审核，请稍后重试")
    except (ImageGenerationError, ImageServiceError):
        raise HTTPException(status_code=500, detail="图片生成失败，请稍后重试。")


@router.post("/{game_id}/characters/{name}/generate-image", response_model=MessageResponse, responses=_IMAGE_RESPONSES)
async def generate_character_image(
    game_id: int, name: str, response: Response,
    story_request: Request,
    options: tuple[bool, str] = Depends(_image_options),
    user_id: Optional[int] = Depends(get_current_user_optional),
) -> MessageResponse:
    """生成人物画像。"""
    return await _image_request(
        ImageCommand(game_id, _require_user(user_id), "character", name), options, response, story_request
    )


@router.post("/{game_id}/characters/{name}/generate-description", response_model=MessageResponse)
async def generate_character_description(  # type: ignore
    game_id: int,
    name: str,
    user_id: Optional[int] = Depends(get_current_user_optional),
    story_request: Request = None,  # type: ignore[assignment]
):
    """生成人物描述（人物描述已存在于角色设定中）"""
    await asyncio.to_thread(_get_player_state, game_id, _require_user(user_id), story_request)
    return MessageResponse(message=f"人物 {name} 描述已存在", success=True)


@router.post("/{game_id}/items/{item_name}/generate-image", response_model=MessageResponse, responses=_IMAGE_RESPONSES)
async def generate_item_image(
    game_id: int, item_name: str, response: Response,
    story_request: Request,
    options: tuple[bool, str] = Depends(_image_options),
    user_id: Optional[int] = Depends(get_current_user_optional),
) -> MessageResponse:
    """生成物品图片。"""
    return await _image_request(
        ImageCommand(game_id, _require_user(user_id), "item", item_name), options, response, story_request
    )


@router.post("/{game_id}/items/{item_name}/generate-description", response_model=MessageResponse)
async def generate_item_description(  # type: ignore
    game_id: int,
    item_name: str,
    user_id: Optional[int] = Depends(get_current_user_optional),
    story_request: Request = None,  # type: ignore[assignment]
):
    """生成物品描述"""
    user_id = _require_user(user_id)
    session, player_state = await asyncio.to_thread(_get_player_state, game_id, user_id, story_request)

    item_data = player_state.items.get(item_name)
    if not item_data:
        raise HTTPException(status_code=404, detail=f"物品 {item_name} 不存在")

    if item_data.get("description") and len(item_data.get("description", "")) > 50:
        return MessageResponse(message=f"物品 {item_name} 描述已存在", success=True)

    try:
        item_service = ItemExtractionService(session.game_loop.ai_generator.ai_client)

        def generate() -> str:
            with collection_edit(game_id, session, player_state, {("items", item_name)}) as draft:
                if player_state.items.get(item_name) is not item_data:
                    raise HTTPException(409, "条目已变化，请重新读取存档")
                entry = draft.items[item_name]
                description = item_service.generate_item_description(
                    item_name=item_name,
                    item_category=entry.get("category", "other"),
                    acquired_context=entry.get("acquired_context", ""),
                    story_context=entry.get("acquired_context", ""),
                    language=session.language,
                )
                if not description:
                    raise HTTPException(status_code=500, detail="描述生成失败")
                draft.update_item(item_name, description=description, description_generated=True)
                return description

        new_description = await asyncio.to_thread(generate)
        return MessageResponse(
            message=f"物品 {item_name} 描述生成成功",
            success=True,
            data={"description": new_description},
        )

    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to generate item description")
        raise HTTPException(status_code=500, detail="物品描述生成失败，请稍后再试")


# ==================== 标志物端点 ====================


@router.post(
    "/{game_id}/landmarks/{landmark_name}/generate-image",
    response_model=MessageResponse, responses=_IMAGE_RESPONSES,
)
async def generate_landmark_image(
    game_id: int, landmark_name: str, response: Response,
    story_request: Request,
    options: tuple[bool, str] = Depends(_image_options),
    user_id: Optional[int] = Depends(get_current_user_optional),
) -> MessageResponse:
    """生成标志物图片。"""
    return await _image_request(
        ImageCommand(game_id, _require_user(user_id), "landmark", landmark_name), options, response, story_request
    )


@router.post(
    "/{game_id}/landmarks/{landmark_name}/generate-description",
    response_model=MessageResponse,
)
async def generate_landmark_description(  # type: ignore
    game_id: int,
    landmark_name: str,
    user_id: Optional[int] = Depends(get_current_user_optional),
    story_request: Request = None,  # type: ignore[assignment]
):
    """生成标志物描述"""
    user_id = _require_user(user_id)
    session, player_state = await asyncio.to_thread(_get_player_state, game_id, user_id, story_request)

    landmark_data = player_state.landmarks.get(landmark_name)
    if not landmark_data:
        raise HTTPException(status_code=404, detail=f"标志物 {landmark_name} 不存在")

    if landmark_data.get("description") and len(landmark_data.get("description", "")) > 50:
        return MessageResponse(message=f"标志物 {landmark_name} 描述已存在", success=True)

    try:
        landmark_service = LandmarkExtractionService(session.game_loop.ai_generator.ai_client)

        def generate() -> str:
            with collection_edit(game_id, session, player_state, {("landmarks", landmark_name)}) as draft:
                if player_state.landmarks.get(landmark_name) is not landmark_data:
                    raise HTTPException(409, "条目已变化，请重新读取存档")
                entry = draft.landmarks[landmark_name]
                description = landmark_service.generate_landmark_description(
                    landmark_name=landmark_name,
                    landmark_category=entry.get("category", "other"),
                    context=entry.get("context", ""),
                    story_context=entry.get("context", ""),
                    language=session.language,
                )
                if not description:
                    raise HTTPException(status_code=500, detail="描述生成失败")
                draft.update_landmark(landmark_name, description=description)
                return description

        new_description = await asyncio.to_thread(generate)
        return MessageResponse(
            message=f"标志物 {landmark_name} 描述生成成功",
            success=True,
            data={"description": new_description},
        )

    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to generate landmark description")
        raise HTTPException(status_code=500, detail="标志物描述生成失败，请稍后再试")


# ==================== 重新生成图片 ====================


@router.post("/{game_id}/characters/{name}/regenerate-image", response_model=MessageResponse, responses=_IMAGE_RESPONSES)
async def regenerate_character_image(
    game_id: int, name: str, request: RegenerateCharacterImageRequest,
    response: Response,
    story_request: Request,
    options: tuple[bool, str] = Depends(_image_options),
    user_id: Optional[int] = Depends(get_current_user_optional),
) -> MessageResponse:
    """根据修改意见重绘人物画像。"""
    return await _image_request(
        ImageCommand(
            game_id, _require_user(user_id), "character", name, request.feedback,
            image_id=request.image_id, image_fingerprint=request.image_fingerprint,
        ),
        options, response, story_request,
    )


@router.post("/{game_id}/items/{item_name}/regenerate-image", response_model=MessageResponse, responses=_IMAGE_RESPONSES)
async def regenerate_item_image(
    game_id: int, item_name: str, request: RegenerateItemImageRequest,
    response: Response,
    story_request: Request,
    options: tuple[bool, str] = Depends(_image_options),
    user_id: Optional[int] = Depends(get_current_user_optional),
) -> MessageResponse:
    """根据修改意见重绘物品图片。"""
    return await _image_request(
        ImageCommand(
            game_id, _require_user(user_id), "item", item_name, request.feedback,
            image_fingerprint=request.image_fingerprint,
        ),
        options, response, story_request,
    )


# ==================== 实体识别 ====================


@router.post("/{game_id}/recognize-entities")
async def recognize_entities(  # type: ignore
    game_id: int,
    request: dict[str, Any],
    story_request: Request,
    user_id: Optional[int] = Depends(get_current_user_optional),
):
    """从历史故事中识别重复出现的实体（物品、人物、地点）"""
    user_id = _require_user(user_id)
    session, player_state = await asyncio.to_thread(_get_player_state, game_id, user_id, story_request)

    # 获取现有实体名称列表
    existing_items = list(player_state.items.keys())
    existing_characters = list(player_state.characters.keys())
    existing_landmarks = list(player_state.landmarks.keys())

    # 添加主角到已存在人物中（避免识别主角）
    character_settings = player_state.character_settings or {}
    player_name = player_state.player_name or character_settings.get("player_name", "")
    if player_name:
        existing_characters.append(player_name)

    try:
        from src.services.entity_recognition_service import \
            EntityRecognitionService

        # 根据游戏进度动态计算阈值
        recognition_history = _build_entity_recognition_history(player_state)
        total_rounds = len(recognition_history)
        default_min = max(1, total_rounds // 15)  # 每15回合+1，最低1
        min_appearances = request.get("min_appearances") or default_min

        recognition_service = EntityRecognitionService(session.game_loop.ai_generator.ai_client)
        # P2-性能修复：实体识别是同步 LLM 调用（缓存未命中时），
        # 移到线程执行，避免阻塞事件循环。
        result = await asyncio.to_thread(
            recognition_service.recognize_from_history,
            round_history=recognition_history,
            existing_items=existing_items,
            existing_characters=existing_characters,
            existing_landmarks=existing_landmarks,
            min_appearances=min_appearances,
            language=session.language,
            eligible_character_names=_build_eligible_recognition_characters(player_state),
        )
        _, current = await asyncio.to_thread(_get_player_state, game_id, user_id, story_request)
        if current is not player_state:
            raise _stale_collection()
        return result
    except HTTPException:
        raise
    except (ValueError, TypeError, KeyError) as e:
        raise HTTPException(status_code=400, detail=f"实体识别失败: {e}")
    except Exception as e:
        logger.exception(f"实体识别失败: {e}")
        raise HTTPException(status_code=500, detail=f"实体识别失败: {e}")


@router.post("/{game_id}/add-entities")
def add_entities(  # type: ignore
    game_id: int,
    request: AddEntitiesRequest,
    user_id: Optional[int] = Depends(get_current_user_optional),
    story_request: Request = None,  # type: ignore[assignment]
):
    """批量添加识别出的实体到收集系统"""
    user_id = _require_user(user_id)
    session, player_state = _get_player_state(game_id, user_id, story_request)
    db = SessionLocal()
    try:
        # Recognition checks names across all three groups, including collisions.
        names = {row.name.strip() for row in (*request.items, *request.characters, *request.landmarks)}
        keys = {(group, name) for group in ("items", "characters", "relationships", "landmarks") for name in names}
        with collection_edit(game_id, session, player_state, keys, generating=False) as draft:
            result = CollectionService(db).add_entities(
                draft,
                [entity.model_dump() for entity in request.items],
                [entity.model_dump() for entity in request.landmarks],
                [entity.model_dump() for entity in request.characters],
                automatic=request.automatic,
            )
        return {
            "message": (
                f"成功添加 {len(result['added_items'])} 个物品, "
                f"{len(result['added_characters'])} 个人物, "
                f"{len(result['added_landmarks'])} 个地点"
            ),
            "success": True,
            "added_items": result["added_items"],
            "added_characters": result["added_characters"],
            "added_landmarks": result["added_landmarks"],
        }
    except HTTPException:
        raise
    except (ValueError, TypeError, KeyError) as e:
        raise HTTPException(status_code=400, detail=f"添加实体失败: {e}")
    except Exception as e:
        logger.exception(f"添加实体失败: {e}")
        raise HTTPException(status_code=500, detail=f"添加实体失败: {e}")
    finally:
        db.close()


# ==================== 物品管理 ====================


@router.post("/{game_id}/characters/create")
def create_character(  # type: ignore
    game_id: int,
    request: CreateCollectionEntityRequest,
    user_id: Optional[int] = Depends(get_current_user_optional),
    story_request: Request = None,  # type: ignore[assignment]
):
    """手动创建人物。"""
    user_id = _require_user(user_id)
    session, player_state = _get_player_state(game_id, user_id, story_request)
    name = request.name.strip()
    db = SessionLocal()
    try:
        keys = {("characters", name), ("relationships", name)}
        with collection_edit(game_id, session, player_state, keys, generating=False) as draft:
            character = CollectionService(db).create_character(draft, name)
        return {"success": True, "character": character}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        db.close()


@router.post("/{game_id}/landmarks/create")
def create_landmark(  # type: ignore
    game_id: int,
    request: CreateCollectionEntityRequest,
    user_id: Optional[int] = Depends(get_current_user_optional),
    story_request: Request = None,  # type: ignore[assignment]
):
    """手动创建地点。"""
    user_id = _require_user(user_id)
    session, player_state = _get_player_state(game_id, user_id, story_request)
    name = request.name.strip()
    db = SessionLocal()
    try:
        keys = {("landmarks", name)}
        with collection_edit(game_id, session, player_state, keys, generating=False) as draft:
            landmark = CollectionService(db).create_landmark(draft, name)
        return {"success": True, "landmark": landmark}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        db.close()


@router.post("/{game_id}/items/create")
async def create_item(  # type: ignore
    game_id: int,
    request: CreateItemRequest,
    user_id: Optional[int] = Depends(get_current_user_optional),
    story_request: Request = None,  # type: ignore[assignment]
):
    """手动创建物品，可选从历史中提取描述"""
    user_id = _require_user(user_id)
    session, player_state = await asyncio.to_thread(_get_player_state, game_id, user_id, story_request)

    name = request.name.strip()

    def create() -> Dict[str, Any]:
        with collection_edit(
            game_id, session, player_state, {("items", name)},
            creating=True, generating=request.generate_description,
        ) as draft:
            return CollectionService.create_item(
                draft, name, ai_client=session.game_loop.ai_generator.ai_client,
                language=session.language, generate_description=request.generate_description,
            )

    try:
        item_info = await asyncio.to_thread(create)

        return {
            "message": f"物品 '{item_info['name']}' 创建成功",
            "success": True,
            "item": item_info,
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to create collection item")
        raise HTTPException(status_code=500, detail="创建物品失败，请稍后重试")


def _delete_entity(
    game_id: int, user_id: int, kind: str, name: str, request: Request,
) -> MessageResponse:
    session, state = _get_player_state(game_id, user_id, request)
    keys = {(kind + "s", name)}
    if kind == "character":
        keys.add(("relationships", name))
    db = SessionLocal()
    try:
        service = CollectionService(db)
        remove = {"character": service.delete_character, "item": service.delete_item,
                  "landmark": service.delete_landmark}[kind]
        with collection_edit(game_id, session, state, keys, generating=False) as draft:
            # FastAPI already decoded the path. Keep literal escapes such as "%41".
            if not remove(game_id, name, draft, delete_images=False, decode_name=False):
                raise HTTPException(status_code=500, detail="删除失败")
        _cleanup_deleted_entity_images(db, service, game_id, user_id, draft.save_branch, kind, name)
        return MessageResponse(message=f"已删除「{name}」")
    except EntityNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except PermissionDeniedError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    finally:
        db.close()


@router.delete("/{game_id}/items/{item_name}")
def delete_item(
    game_id: int,
    item_name: str,
    user_id: Optional[int] = Depends(get_current_user_optional),
    story_request: Request = None,  # type: ignore[assignment]
) -> MessageResponse:
    """删除物品"""
    return _delete_entity(game_id, _require_user(user_id), "item", item_name, story_request)


@router.delete("/{game_id}/characters/{character_name}")
def delete_character(
    game_id: int,
    character_name: str,
    user_id: Optional[int] = Depends(get_current_user_optional),
    story_request: Request = None,  # type: ignore[assignment]
) -> MessageResponse:
    """删除人物"""
    return _delete_entity(game_id, _require_user(user_id), "character", character_name, story_request)


@router.delete("/{game_id}/landmarks/{landmark_name}")
def delete_landmark(
    game_id: int,
    landmark_name: str,
    user_id: Optional[int] = Depends(get_current_user_optional),
    story_request: Request = None,  # type: ignore[assignment]
) -> MessageResponse:
    """删除地点/标志物"""
    return _delete_entity(game_id, _require_user(user_id), "landmark", landmark_name, story_request)

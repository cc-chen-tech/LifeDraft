"""Image generation router - 图片生成API路由"""

import asyncio
import hashlib
import json
import logging
import threading
import time
from dataclasses import replace
from datetime import datetime
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.params import Query
from fastapi.responses import StreamingResponse
from sqlalchemy import or_
from sqlalchemy.orm import Session, aliased
from starlette.concurrency import run_in_threadpool

from src.api.deps import get_current_user, get_current_user_optional, get_session
from src.api.routers.image_failures import (image_failure_http_exception,
                                            public_image_failure)
from src.api.schemas import (BatchGenerateCharactersRequest,
                             GenerateImageRequest,
                             GenerateOpeningIllustrationRequest,
                             GenerateRoundSceneRequest, ImageListResponse,
                             ImageResponse, MessageResponse,
                             OpeningIllustrationResponse,
                             PortraitImageGenerationJobResponse,
                             RegenerateFreshImageRequest,
                             RegenerateImageRequest,
                             RegenerateOpeningIllustrationRequest,
                             RegenerateRoundSceneRequest, RoundSceneResponse)
from src.api.schemas import (CreatePortraitCandidatesRequest, PortraitCandidateBatchResponse,
                             PortraitSelectionResponse, SelectPortraitRequest)
from src.services.portrait_selection import (
    rewound_character_gallery, scene_portrait, select_portrait, selected_portrait_id,
)
from src.services.portrait_candidate_jobs import (
    enqueue_candidate_batch, candidate_batch_state, retry_candidate_batch, _batch_state,
)
from src.database.models import PortraitCandidateBatch
from src.database.models import Game
from src.database.models import Image as ImageModel
from src.database.models import PortraitImageGenerationJob, SceneImage, User
from src.game.pending_weekly_scene import lookup_numbers, pending_weekly_scene, weekly_scene_slot
from src.services.image.ownership import ImageWriteConflict, ImageWriteOrigin, StoredImage, lock_image_game
from src.services.image.reference_source import PublishedImageReadError, read_published_bytes
from src.services.image.scene_references import Selection as SceneReferenceSelection
from src.services.image.scene_source import (
    SceneSource, SceneSourceGuard, SceneVersionConflict, saved_scene_state, scene_history, scene_source,
)
from src.services.image_service import (ImageContentError,
                                        ImageProviderServiceError, ImageService,
                                        ImageServiceError, SceneRedrawConflict)
from src.services.image_storage import ImageStorageError, ImageStorageService
from src.services.portrait_image_jobs import (PortraitImageJobService, _origin_is_current,
                                              schedule_portrait_image_job)
from src.observability.request_context import bind_current_context

logger = logging.getLogger(__name__)
router = APIRouter()

_scene_image_latest: Dict[str, Dict[str, Any]] = {}
# P3-内存修复：为每个缓存事件记录发布时间，支持 TTL 淘汰与总量上限。
_scene_image_published_at: Dict[str, float] = {}
_scene_image_inflight: set[str] = set()
_scene_image_state_lock = threading.Lock()
_scene_waiters: Dict[int, Dict[asyncio.Event, asyncio.AbstractEventLoop]] = {}
SCENE_EVENT_CACHE_TTL = 3600.0  # 1 小时
SCENE_EVENT_CACHE_MAX_ENTRIES = 1000


def _get_event_key(
    game_id: int, week: int, round_number: int, stage: str, source_key: Optional[str] = None
) -> str:
    """Return the stable SSE cache key for a scene image event."""
    slot = f"{game_id}:{week}:{round_number}:{stage}"
    return f"{slot}:{source_key}" if source_key else slot


def _scene_input_digest(
    story_text: str, character_settings: dict, player_name: str, player_image_id: Optional[int],
    *, db: Session, game_id: int, week: int, round_number: int,
) -> str:
    # Only terminal moderation failures need this fingerprint. A replacement
    # portrait or earlier frame allows a new attempt on otherwise unchanged text.
    names = []
    for section, field in (("relationships", "key_people"), ("family", "family_members")):
        group = character_settings.get(section)
        members = group.get(field) if isinstance(group, dict) else None
        if isinstance(members, list):
            names.extend(str(m["name"]) for m in members if isinstance(m, dict) and m.get("name"))
    revision = SceneReferenceSelection(
        game_id, story_text, player_name, tuple(names), (week, round_number),
    ).revision(db)
    inputs = json.dumps(
        [story_text, character_settings, player_name, player_image_id, revision],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(inputs.encode()).hexdigest()


def _prune_scene_image_cache_locked() -> None:
    """淘汰过期/超量的场景事件缓存条目（调用方必须持有 _scene_image_state_lock）。"""
    now = time.time()
    expired = [
        key
        for key, published_at in _scene_image_published_at.items()
        if now - published_at > SCENE_EVENT_CACHE_TTL
    ]
    for key in expired:
        _scene_image_latest.pop(key, None)
        _scene_image_published_at.pop(key, None)
    if len(_scene_image_latest) > SCENE_EVENT_CACHE_MAX_ENTRIES:
        oldest = sorted(_scene_image_published_at.items(), key=lambda item: item[1])
        for key, _ in oldest[: len(_scene_image_latest) - SCENE_EVENT_CACHE_MAX_ENTRIES]:
            _scene_image_latest.pop(key, None)
            _scene_image_published_at.pop(key, None)


def _publish_scene_image_event(event: Dict[str, Any]) -> None:
    """Publish a scene image event into the latest-event SSE cache."""
    key = _get_event_key(
        int(event["game_id"]),
        int(event.get("week") or 0),
        int(event.get("round_number") or 0),
        str(event.get("stage") or "result"),
        event.get("_source_key"),
    )
    with _scene_image_state_lock:
        _scene_image_latest[key] = event
        _scene_image_published_at[key] = time.time()
        _prune_scene_image_cache_locked()
        listeners = list(_scene_waiters.get(int(event["game_id"]), {}).items())
    for changed, loop in listeners:
        try:
            loop.call_soon_threadsafe(changed.set)
        except RuntimeError:
            # The client loop can close after we snapshot the listeners.
            logger.debug("Scene stream closed during publication")


async def _wait_for_scene_change(game_id: int, emitted_at: Dict[str, str]) -> None:
    changed = asyncio.Event()
    with _scene_image_state_lock:
        # Do not lose a publication between the last yield and registration.
        if any(
            event.get("game_id") == game_id
            and emitted_at.get(key) != str(event.get("timestamp", ""))
            for key, event in _scene_image_latest.items()
        ):
            return
        _scene_waiters.setdefault(game_id, {})[changed] = asyncio.get_running_loop()
    try:
        await asyncio.wait_for(changed.wait(), timeout=15)
    except asyncio.TimeoutError:
        pass  # Send the periodic heartbeat.
    finally:
        with _scene_image_state_lock:
            del _scene_waiters[game_id][changed]
            if not _scene_waiters[game_id]:
                del _scene_waiters[game_id]


def _scene_failure_detail(event: Dict[str, Any]) -> Dict[str, object]:
    """Return only the safe public fields from a cached terminal event."""
    detail: Dict[str, object] = {
        "code": str(event.get("code") or "image_generation_failed"),
        "message": str(event.get("message") or "场景插画生成失败，请稍后重试"),
        "retryable": bool(event.get("retryable", True)),
    }
    if event.get("provider_trace_id"):
        detail["provider_trace_id"] = str(event["provider_trace_id"])
    return detail


async def _drain_pending_events() -> None:
    """Compatibility task hook for app lifespan; events are cached synchronously."""
    while True:
        await asyncio.sleep(60)


class _SceneReadView:
    """Intersect the durable story with the owner's in-process view after a rewind."""

    def __init__(self, db: Session, game_id: int, user_id: int):
        from src.api.session_store import session_store

        self.saved = saved_scene_state(db, game_id)
        self.history = scene_history(self.saved)
        session = session_store.get(game_id, user_id)
        state = session.game_loop.player_state if session else None
        # Only read existing fields. Never restore a loop or serialize its entire history.
        self.active = vars(state).copy() if state is not None else None
        if self.active is not None and self.active.get("prior_narrative"):
            self.active["_scene_archive"] = self.saved.get("_scene_archive")
        self.active_history = scene_history(self.active) if self.active is not None else {}
        self.pending = pending_weekly_scene(self.saved)
        self.active_pending = pending_weekly_scene(self.active or {})
        self.first_load = self.active_pending is not None and self.active_pending.loaded_from(
            state, self.saved
        )
        # Only a verified projection of this pending event can supply omitted zeroes.
        # Leave unrelated partial archives and the stored JSON untouched.
        self.weekly_defaults = self.first_load and (
            "week" not in self.saved or "current_round" not in self.saved
        )
        if self.first_load:
            self.pending = self.active_pending

    def physical_slot(self, week: int, number: int) -> tuple[int, int]:
        if self.pending and (week, number) == self.pending.public:
            return self.pending.physical
        return week, number

    def public_fields(
        self, week: int, number: int, story_date: Any, day_index: Any
    ) -> dict[str, Any]:
        if self.pending and (week, number) == self.pending.physical:
            week, number = self.pending.public
            story_date, day_index = self.pending.story_date, self.pending.day_index
        return dict(week=week, round_number=number, story_date=story_date, day_index=day_index)

    def is_default_slot(self, week: int, number: int) -> bool:
        return self.weekly_defaults and self.pending is not None and self.pending.physical == (week, number)

    def source(self, week: int, number: int) -> Optional[SceneSource]:
        raw = self.saved
        if self.is_default_slot(week, number):
            raw = {"week": 0, "current_round": 0, **raw}
        saved = scene_source(raw, week, number, self.history)
        if self.active is not None:
            active = scene_source(self.active, week, number, self.active_history)
            if self.active_pending and (week, number) == self.active_pending.physical:
                if self.pending != self.active_pending:
                    return None
                if self.first_load:
                    weekly = replace(active, day_index=None, story_date=None)
                    return saved if weekly == saved else None
            if active != saved:
                return active if active.migrated_from(saved) else None
        return saved

    def read_source(self, week: int, number: int) -> Optional[SceneSource]:
        # The service still sees a weekly snapshot on first load. Even then,
        # a row with an explicit conflicting calendar date cannot be displayed.
        source = self.source(week, number)
        if source and self.first_load and self.pending and (week, number) == self.pending.physical:
            return replace(source, day_index=self.pending.day_index, story_date=self.pending.story_date)
        return source

    def includes(self, row: SceneImage) -> bool:
        source = self.read_source(int(row.week), int(row.round_number))
        return source is not None and source.includes(row)


@router.get("/scene/events/{game_id}")
async def scene_image_events(
    request: Request,
    game_id: int,
    once: bool = Query(default=False, description="测试或一次性读取时返回首批事件后直接关闭连接"),
    db: Session = Depends(get_session, scope="function"),
    user: int = Depends(get_current_user),
):
    """Stream the latest scene image generation event for a game."""
    verify_game_ownership(db, game_id, user)
    bind = db.get_bind()

    async def event_stream():
        emitted_at: Dict[str, str] = {}
        emitted_events = 0
        while True:
            emitted_this_tick = False
            with _scene_image_state_lock:
                snapshot = list(_scene_image_latest.items())
            pending = []
            for key, event in snapshot:
                timestamp = str(event.get("timestamp", ""))
                if int(event.get("game_id", -1)) != game_id or emitted_at.get(key) == timestamp:
                    continue
                emitted_at[key] = timestamp
                pending.append(event)
            if pending:
                # The request session closes before the first SSE frame. Query once per
                # pending batch, never for a heartbeat or while awaiting a subscriber.
                with Session(bind) as reader:
                    paths = {
                        event["scene_id"] for event in pending if "_storage_path" in event
                    }
                    published = {
                        row.scene_id: row for row in reader.query(
                            SceneImage.scene_id, SceneImage.storage_path,
                            SceneImage.story_date, SceneImage.day_index,
                        ).filter(SceneImage.game_id == game_id, SceneImage.scene_id.in_(paths))
                    } if paths else {}
                    view = _SceneReadView(reader, game_id, user)
            for event in pending:
                source = view.read_source(event["week"], event["round_number"])
                if source is None or not source.matches(event.get("_source_key"), event["stage"]):
                    continue
                if "_storage_path" in event:
                    row = published.get(event["scene_id"])
                    if (
                        row is None or row.storage_path != event["_storage_path"]
                        or not source.matches_date(row.story_date, row.day_index)
                    ):
                        continue
                emitted_this_tick = True
                public_event = {k: v for k, v in event.items() if not k.startswith("_")}
                if view.pending and (event["week"], event["round_number"]) == view.pending.physical:
                    public_event.update(view.public_fields(*view.pending.physical, None, None))
                yield f"data: {json.dumps(public_event, ensure_ascii=False)}\n\n"
                emitted_events += 1

            if once and emitted_this_tick:
                break

            if not emitted_this_tick:
                heartbeat = {
                    "type": "heartbeat",
                    "game_id": game_id,
                    "round_number": 0,
                    "week": 0,
                    "stage": "result",
                    "timestamp": datetime.utcnow().isoformat(),
                }
                yield f"data: {json.dumps(heartbeat, ensure_ascii=False)}\n\n"
                emitted_events += 1

            if once:
                if emitted_events:
                    break
                continue

            if await request.is_disconnected():
                break
            await _wait_for_scene_change(game_id, emitted_at)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


def verify_game_ownership(db: Session, game_id: int, user_id: int) -> Game:
    """
    验证游戏归属权

    Args:
        db: 数据库会话
        game_id: 游戏ID
        user_id: 用户ID

    Returns:
        Game对象

    Raises:
        HTTPException: 如果游戏不存在或不属于该用户
    """
    game = db.query(Game).filter(Game.game_id == game_id).first()

    if not game:
        raise HTTPException(status_code=404, detail="游戏不存在或无权访问")

    # ★ 向后兼容：如果游戏没有user_id（旧数据），允许所有登录用户访问
    if game.user_id is not None and game.user_id != user_id:
        raise HTTPException(status_code=404, detail="游戏不存在或无权访问")

    return game


def verify_image_ownership(db: Session, image_id: int, user_id: int) -> ImageModel:
    """
    验证图片归属权（通过游戏关联）

    Args:
        db: 数据库会话
        image_id: 图片ID
        user_id: 用户ID

    Returns:
        ImageModel对象

    Raises:
        HTTPException: 如果图片不存在或不属于该用户
    """
    return _owned_image(db, image_id, user_id)[0]


def _owned_image(db: Session, image_id: int, user_id: int) -> tuple[ImageModel, Game]:
    image = db.query(ImageModel).filter(ImageModel.image_id == image_id).first()

    if not image:
        raise HTTPException(status_code=404, detail="图片不存在")

    game = verify_game_ownership(db, int(image.game_id), user_id)  # type: ignore[arg-type]
    return image, game


def _image_write_origin(db: Session, image_id: int, user_id: Optional[int]) -> ImageWriteOrigin:
    if not user_id:
        raise HTTPException(status_code=401, detail="未登录")
    image, game = _owned_image(db, image_id, user_id)
    return ImageWriteOrigin.capture(image, game)


@router.post("/generate", response_model=ImageListResponse)
async def generate_image(
    req: GenerateImageRequest,
    db: Session = Depends(get_session),
    user: Optional[User] = Depends(get_current_user_optional),
):
    """
    生成图片

    支持生成人物形象、地点、物品等图片
    人物形象默认并行生成4张不同姿势的全身像
    """
    logger.info(
        f"Generating image: type={req.image_type}, name={req.entity_name}, game={req.game_id}"
    )

    # ★ 权限验证：必须登录
    if not user:
        raise HTTPException(status_code=401, detail="未登录")

    # ★ 权限验证：验证游戏归属
    verify_game_ownership(db, req.game_id, user)  # user 已经是 user_id (int)

    try:
        service = ImageService(db)

        if req.image_type == "character":
            # 人物形象：生成1张
            image_models = await run_in_threadpool(
                service.generate_character_image,
                game_id=req.game_id,
                name=req.entity_name,
                description=req.description,
                era=req.era,
                entity_key=req.entity_key,
                metadata=req.extra_context,
                num_images=1,  # ★ 只生成1张，减少等待时间
                feedback=req.feedback,  # ★ 传递用户反馈
            )
            return ImageListResponse(
                images=[
                    ImageResponse(
                        image_id=int(img.image_id),  # type: ignore[arg-type]
                        game_id=int(img.game_id),  # type: ignore[arg-type]
                        image_type=str(img.image_type),  # type: ignore[arg-type]
                        entity_name=str(img.entity_name),  # type: ignore[arg-type]
                        entity_key=str(img.entity_key) if img.entity_key else None,  # type: ignore[arg-type]
                        image_url=service.get_image_url(img),
                        prompt_used=str(img.prompt_text),  # type: ignore[arg-type]
                        version=int(img.version),  # type: ignore[arg-type]
                        created_at=(img.created_at.isoformat() if img.created_at else None),
                    )
                    for img in image_models
                ],
                total=len(image_models),
            )
        elif req.image_type == "location":
            image_model = await run_in_threadpool(
                service.generate_location_image,
                game_id=req.game_id,
                name=req.entity_name,
                description=req.description,
                era=req.era,
                metadata=req.extra_context,
            )
            return ImageListResponse(
                images=[
                    ImageResponse(
                        image_id=int(image_model.image_id),  # type: ignore[arg-type]
                        game_id=int(image_model.game_id),  # type: ignore[arg-type]
                        image_type=str(image_model.image_type),  # type: ignore[arg-type]
                        entity_name=str(image_model.entity_name),  # type: ignore[arg-type]
                        entity_key=str(image_model.entity_key) if image_model.entity_key else None,  # type: ignore[arg-type]
                        image_url=service.get_image_url(image_model),
                        prompt_used=str(image_model.prompt_text),  # type: ignore[arg-type]
                        version=int(image_model.version),  # type: ignore[arg-type]
                        created_at=(
                            image_model.created_at.isoformat() if image_model.created_at else None
                        ),
                    )
                ],
                total=1,
            )
        elif req.image_type == "item":
            image_model = await run_in_threadpool(
                service.generate_item_image,
                game_id=req.game_id,
                name=req.entity_name,
                description=req.description,
                era=req.era,
                metadata=req.extra_context,
            )
            return ImageListResponse(
                images=[
                    ImageResponse(
                        image_id=int(image_model.image_id),  # type: ignore[arg-type]
                        game_id=int(image_model.game_id),  # type: ignore[arg-type]
                        image_type=str(image_model.image_type),  # type: ignore[arg-type]
                        entity_name=str(image_model.entity_name),  # type: ignore[arg-type]
                        entity_key=str(image_model.entity_key) if image_model.entity_key else None,  # type: ignore[arg-type]
                        image_url=service.get_image_url(image_model),
                        prompt_used=str(image_model.prompt_text),  # type: ignore[arg-type]
                        version=int(image_model.version),  # type: ignore[arg-type]
                        created_at=(
                            image_model.created_at.isoformat() if image_model.created_at else None
                        ),
                    )
                ],
                total=1,
            )
        else:
            raise HTTPException(status_code=400, detail=f"不支持的图片类型: {req.image_type}")

    except ImageProviderServiceError as e:
        logger.warning(
            "Image provider failure: route=generate code=%s category=%s trace_id=%s",
            e.code,
            e.category,
            e.provider_trace_id,
        )
        raise image_failure_http_exception(e)
    except ImageContentError as e:
        # ★ 内容审核错误 - 返回 400 而不是 500，让用户知道是输入问题
        logger.warning(f"Content inspection failed: {e}")
        # 返回友好的字符串消息，前端可以直接显示
        raise HTTPException(
            status_code=400,
            detail="您的修改描述可能包含敏感内容，无法生成图片。请尝试使用其他描述方式，如：穿着简洁的衣服、换一套服装等。",
        )
    except ImageServiceError as e:
        logger.error(f"Image generation failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    except (ValueError, TypeError, KeyError) as e:
        logger.warning(f"Invalid data in generate_image: {e}")
        raise HTTPException(status_code=400, detail=f"参数错误: {e}")
    except Exception as e:
        logger.exception(f"Unexpected error in generate_image: {e}")
        raise HTTPException(status_code=500, detail=f"图片生成失败: {e}")


@router.post("/character/candidates", status_code=202, response_model=PortraitCandidateBatchResponse)
def create_candidates(req: CreatePortraitCandidatesRequest,
                      db: Session = Depends(get_session), user: int = Depends(get_current_user)):
    verify_game_ownership(db, req.game_id, user)
    job = enqueue_candidate_batch(db, user, req.game_id, req.mode)
    schedule_portrait_image_job(int(job.job_id))
    batch = db.query(PortraitCandidateBatch).filter_by(job_id=job.job_id).one()
    return _batch_state(db, batch)


@router.get("/character/selection", response_model=Optional[PortraitSelectionResponse])
def get_portrait_selection(game_id: int,
                           db: Session = Depends(get_session), user: int = Depends(get_current_user)):
    verify_game_ownership(db, game_id, user)
    image_id = selected_portrait_id(db, game_id)
    return PortraitSelectionResponse(game_id=game_id, image_id=image_id) if image_id is not None else None


@router.put("/character/selection", response_model=PortraitSelectionResponse)
def put_portrait_selection(req: SelectPortraitRequest,
                           db: Session = Depends(get_session), user: int = Depends(get_current_user)):
    verify_game_ownership(db, req.game_id, user)
    try:
        image = select_portrait(db, req.game_id, req.image_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return PortraitSelectionResponse(game_id=req.game_id, image_id=int(image.image_id))


@router.get("/character/candidates", response_model=Optional[PortraitCandidateBatchResponse])
def get_candidates(game_id: int, db: Session = Depends(get_session), user: int = Depends(get_current_user)):
    verify_game_ownership(db, game_id, user)
    return candidate_batch_state(db, game_id, user)


@router.post("/character/candidates/{batch_id}/retry", status_code=202,
             response_model=PortraitCandidateBatchResponse)
def retry_candidates(batch_id: int, db: Session = Depends(get_session), user: int = Depends(get_current_user)):
    batch = db.get(PortraitCandidateBatch, batch_id)
    if batch is None or batch.user_id != user:
        raise HTTPException(status_code=404, detail="候选批次不存在")
    verify_game_ownership(db, batch.game_id, user)
    job = retry_candidate_batch(db, batch_id, user)
    schedule_portrait_image_job(int(job.job_id))
    return _batch_state(db, batch)


def _portrait_job_response(job: PortraitImageGenerationJob) -> PortraitImageGenerationJobResponse:
    return PortraitImageGenerationJobResponse(
        job_id=int(job.job_id),
        game_id=int(job.game_id),
        status=str(job.status),
        image_id=int(job.image_id) if job.image_id is not None else None,
        attempt_count=int(job.attempt_count),
        error_code=str(job.error_code) if job.error_code else None,
        error_message=str(job.error_message) if job.error_message else None,
        created_at=job.created_at.isoformat() if job.created_at else None,
        updated_at=job.updated_at.isoformat() if job.updated_at else None,
    )


@router.post(
    "/character/generate-async",
    response_model=PortraitImageGenerationJobResponse,
    status_code=202,
)
async def enqueue_character_portrait(
    req: GenerateImageRequest,
    db: Session = Depends(get_session),
    user: Optional[int] = Depends(get_current_user_optional),
) -> PortraitImageGenerationJobResponse:
    """Queue a durable main-character portrait without holding the browser request open."""
    if user is None:
        raise HTTPException(status_code=401, detail="未登录")
    if req.image_type != "character" or req.entity_key not in (None, "player_main"):
        raise HTTPException(status_code=422, detail="该接口仅支持主角人物形象")

    verify_game_ownership(db, req.game_id, user)
    request_json = req.model_dump()
    request_json["entity_key"] = "player_main"
    job, _ = PortraitImageJobService(db).enqueue(user, request_json)
    schedule_portrait_image_job(int(job.job_id))
    return _portrait_job_response(job)


def _enqueue_main_portrait_regeneration(
    db: Session,
    user: int,
    image_id: int,
    operation: str,
    feedback: Optional[str] = None,
    new_description: Optional[str] = None,
    use_deepseek_prompt: bool = True,
) -> PortraitImageGenerationJobResponse:
    source = verify_image_ownership(db, image_id, user)
    if source.image_type != "character" or source.entity_key != "player_main" or not source.is_active:
        raise HTTPException(status_code=422, detail="只能重新生成当前主角形象")
    try:
        job, _ = PortraitImageJobService(db).enqueue(user, {
            "game_id": int(source.game_id),
            "entity_key": "player_main",
            "operation": operation,
            "source_image_id": int(source.image_id),
            "source_fingerprint": StoredImage.capture(source).fingerprint(),
            "feedback": feedback,
            "new_description": new_description,
            "use_deepseek_prompt": use_deepseek_prompt,
        })
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    schedule_portrait_image_job(int(job.job_id))
    return _portrait_job_response(job)


@router.post(
    "/character/regenerate-async",
    response_model=PortraitImageGenerationJobResponse,
    status_code=202,
)
async def enqueue_character_regeneration(
    req: RegenerateImageRequest,
    db: Session = Depends(get_session),
    user: Optional[int] = Depends(get_current_user_optional),
) -> PortraitImageGenerationJobResponse:
    if user is None:
        raise HTTPException(status_code=401, detail="未登录")
    return _enqueue_main_portrait_regeneration(
        db, user, req.image_id, "regenerate", req.feedback, req.new_description
    )


@router.post(
    "/character/regenerate-fresh-async",
    response_model=PortraitImageGenerationJobResponse,
    status_code=202,
)
async def enqueue_character_fresh_regeneration(
    req: RegenerateFreshImageRequest,
    db: Session = Depends(get_session),
    user: Optional[int] = Depends(get_current_user_optional),
) -> PortraitImageGenerationJobResponse:
    if user is None:
        raise HTTPException(status_code=401, detail="未登录")
    return _enqueue_main_portrait_regeneration(
        db, user, req.image_id, "regenerate_fresh", use_deepseek_prompt=req.use_deepseek_prompt
    )


@router.get(
    "/character/jobs/latest",
    response_model=Optional[PortraitImageGenerationJobResponse],
)
async def get_latest_character_portrait_job(
    game_id: int,
    db: Session = Depends(get_session),
    user: Optional[int] = Depends(get_current_user_optional),
) -> Optional[PortraitImageGenerationJobResponse]:
    """Return the latest durable portrait job for the authenticated game owner."""
    if user is None:
        raise HTTPException(status_code=401, detail="未登录")
    verify_game_ownership(db, game_id, user)
    job = PortraitImageJobService(db).latest_for_game(user, game_id)
    if job is not None and job.status == "queued":
        schedule_portrait_image_job(int(job.job_id))
    return _portrait_job_response(job) if job else None


@router.get(
    "/character/jobs/{job_id}",
    response_model=PortraitImageGenerationJobResponse,
)
async def get_character_portrait_job(
    job_id: int,
    db: Session = Depends(get_session),
    user: Optional[int] = Depends(get_current_user_optional),
) -> PortraitImageGenerationJobResponse:
    """Return an owned portrait job by id for polling after refresh or relogin."""
    if user is None:
        raise HTTPException(status_code=401, detail="未登录")
    job = (
        db.query(PortraitImageGenerationJob)
        .filter(
            PortraitImageGenerationJob.job_id == job_id,
            PortraitImageGenerationJob.user_id == user,
        )
        .first()
    )
    if job is None:
        raise HTTPException(status_code=404, detail="人物形象任务不存在或无权访问")
    verify_game_ownership(db, int(job.game_id), user)
    if not _origin_is_current(db, job):
        raise HTTPException(status_code=409, detail="存档已更新，请刷新后重试")
    if job.status == "queued":
        schedule_portrait_image_job(int(job.job_id))
    return _portrait_job_response(job)


@router.post("/batch-characters", response_model=ImageListResponse)
async def batch_generate_character_images(
    req: BatchGenerateCharactersRequest,
    db: Session = Depends(get_session),
    user: Optional[User] = Depends(get_current_user_optional),
):
    """
    批量生成关键人物画像

    从 character_settings 中提取 family_members 和 key_people，
    为每个人物生成画像。
    使用 DeepSeek 生成描述，然后用 qwen-image-max 生成图片。
    """
    logger.info(f"Batch generating character images for game {req.game_id}")

    # ★ 权限验证：必须登录
    if not user:
        raise HTTPException(status_code=401, detail="未登录")

    # ★ 权限验证：验证游戏归属
    verify_game_ownership(db, req.game_id, user)

    # 提取所有需要生成画像的人物
    characters_to_generate = []

    # 1. 从 family 中提取家庭成员
    family = req.character_settings.get("family", {})
    family_members = family.get("family_members", [])
    for member in family_members:
        if isinstance(member, dict) and member.get("name"):
            characters_to_generate.append(
                {
                    "name": member.get("name"),
                    "role": member.get("role", "家庭成员"),
                    "gender": member.get("gender"),
                    "age": member.get("age"),
                    "description": member.get("relationship", ""),
                }
            )

    # 2. 从 relationships 中提取关键人物
    relationships = req.character_settings.get("relationships", {})
    key_people = relationships.get("key_people", [])
    for person in key_people:
        if isinstance(person, dict) and person.get("name"):
            characters_to_generate.append(
                {
                    "name": person.get("name"),
                    "role": person.get("role", "关键人物"),
                    "gender": person.get("gender"),
                    "age": person.get("age"),
                    "description": person.get("relationship_desc", "")
                    or person.get("relationship", ""),
                }
            )

    if not characters_to_generate:
        logger.info("No characters found to generate images for")
        return ImageListResponse(images=[], total=0)

    logger.info(
        f"Found {len(characters_to_generate)} characters to generate: {[c['name'] for c in characters_to_generate]}"
    )

    # 提取时代背景
    era = "现代"
    era_setting = req.character_settings.get("era", {})
    if isinstance(era_setting, dict):
        era = era_setting.get("era_name") or era_setting.get("era_description") or "现代"

    # 批量生成
    service = ImageService(db)
    all_images = []

    for idx, char in enumerate(characters_to_generate):
        try:
            # ★ 如果不是第一个人，添加延迟避免速率限制
            if idx > 0:
                import asyncio

                await asyncio.sleep(3)  # 每次生成间隔3秒

            # 构建描述
            desc_parts = []
            if char.get("age"):
                desc_parts.append(f"{char['age']}岁")
            if char.get("gender"):
                desc_parts.append(str(char["gender"]))
            if char.get("description"):
                desc_parts.append(char["description"])

            description = "，".join(desc_parts) if desc_parts else "一个普通人"

            # 生成 entity_key
            entity_key = f"npc_{char['name']}"

            logger.info(f"Generating image for {char['name']} ({char['role']}): {description}")

            image_models = await run_in_threadpool(
                service.generate_character_image,
                game_id=req.game_id,
                name=char["name"],
                description=description,
                era=era,
                entity_key=entity_key,
                metadata={
                    "role": char["role"],
                    "character_settings": req.character_settings,
                },
                num_images=1,
            )

            for img in image_models:
                all_images.append(
                    ImageResponse(
                        image_id=int(img.image_id),  # type: ignore[arg-type]
                        game_id=int(img.game_id),  # type: ignore[arg-type]
                        image_type=str(img.image_type),  # type: ignore[arg-type]
                        entity_name=str(img.entity_name),  # type: ignore[arg-type]
                        entity_key=str(img.entity_key) if img.entity_key else None,  # type: ignore[arg-type]
                        image_url=service.get_image_url(img),
                        prompt_used=str(img.prompt_text),  # type: ignore[arg-type]
                        version=int(img.version),  # type: ignore[arg-type]
                        created_at=(img.created_at.isoformat() if img.created_at else None),
                    )
                )

        except ImageProviderServiceError as e:
            logger.warning(
                "Image provider failure: route=batch-characters code=%s category=%s trace_id=%s",
                e.code,
                e.category,
                e.provider_trace_id,
            )
            raise image_failure_http_exception(e)
        except ImageContentError as e:
            logger.warning(f"Content inspection failed for {char['name']}: {e}")
            # 跳过这个人物，继续生成其他人物
            continue
        except (ValueError, TypeError, KeyError) as e:
            logger.warning(f"Invalid data generating image for {char['name']}: {e}")
            continue
        except Exception as e:
            error_str = str(e)
            # ★ 检测 429 速率限制错误
            if "429" in error_str or "RateQuota" in error_str or "rate limit" in error_str.lower():
                logger.warning(f"Rate limit hit for {char['name']}, waiting 10 seconds...")
                import asyncio

                await asyncio.sleep(10)  # 等待10秒后重试一次
                try:
                    image_models = await run_in_threadpool(
                        service.generate_character_image,
                        game_id=req.game_id,
                        name=char["name"],
                        description=description,
                        era=era,
                        entity_key=entity_key,
                        metadata={
                            "role": char["role"],
                            "character_settings": req.character_settings,
                        },
                        num_images=1,
                    )
                    for img in image_models:
                        all_images.append(
                            ImageResponse(
                                image_id=int(img.image_id),  # type: ignore[arg-type]
                                game_id=int(img.game_id),  # type: ignore[arg-type]
                                image_type=str(img.image_type),  # type: ignore[arg-type]
                                entity_name=str(img.entity_name),  # type: ignore[arg-type]
                                entity_key=str(img.entity_key) if img.entity_key else None,  # type: ignore[arg-type]
                                image_url=service.get_image_url(img),
                                prompt_used=str(img.prompt_text),  # type: ignore[arg-type]
                                version=int(img.version),  # type: ignore[arg-type]
                                created_at=(img.created_at.isoformat() if img.created_at else None),
                            )
                        )
                    logger.info(f"Retry succeeded for {char['name']}")
                    continue
                except (OSError, IOError) as retry_err:
                    logger.error(f"Retry IO error for {char['name']}: {retry_err}")
                except Exception as retry_err:
                    logger.exception(f"Retry unexpected error for {char['name']}: {retry_err}")

            logger.error(f"Failed to generate image for {char['name']}: {e}")
            # 跳过这个人物，继续生成其他人物
            continue

    logger.info(f"Batch generation complete: {len(all_images)} images generated")

    return ImageListResponse(
        images=all_images,
        total=len(all_images),
    )


@router.post("/opening-illustration", response_model=OpeningIllustrationResponse)
async def generate_opening_illustration(
    req: GenerateOpeningIllustrationRequest,
    db: Session = Depends(get_session),
    user: Optional[User] = Depends(get_current_user_optional),
):
    """
    生成开场故事插画

    使用 DeepSeek 分析故事文本，选择重要场景，
    然后使用千问 image-edit 模型生成插画。
    如果有玩家形象图片，会将其作为参考以保持人物一致性。
    """
    logger.info(f"Generating opening illustration for game {req.game_id}")

    # ★ 权限验证：必须登录
    if not user:
        raise HTTPException(status_code=401, detail="未登录")

    # ★ 权限验证：验证游戏归属
    verify_game_ownership(db, req.game_id, user)

    try:
        service = ImageService(db)
        image_model = await run_in_threadpool(
            service.generate_opening_illustration,
            game_id=req.game_id,
            story_text=req.story_text,
            character_settings=req.character_settings,
            player_name=req.player_name,
            player_image_id=req.player_image_id,
        )

        return OpeningIllustrationResponse(
            image_id=int(image_model.image_id),  # type: ignore[arg-type]
            game_id=int(image_model.game_id),  # type: ignore[arg-type]
            image_url=service.get_image_url(image_model),
            scene_description=image_model.metadata_json.get("scene_description", ""),
            prompt_used=str(image_model.prompt_text),  # type: ignore[arg-type]
            created_at=(image_model.created_at.isoformat() if image_model.created_at else None),
        )

    except ImageProviderServiceError as e:
        logger.warning(
            "Image provider failure: route=opening-illustration code=%s category=%s trace_id=%s",
            e.code,
            e.category,
            e.provider_trace_id,
        )
        raise image_failure_http_exception(e)
    except ImageContentError as e:
        logger.warning(f"Content inspection failed for opening illustration: {e}")
        raise HTTPException(
            status_code=400,
            detail="生成插画时触发了内容安全审核。请尝试使用其他描述方式。",
        )
    except ImageServiceError as e:
        logger.error(f"Opening illustration generation failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    except (ValueError, TypeError, KeyError) as e:
        logger.warning(f"Invalid data in generate_opening_illustration: {e}")
        raise HTTPException(status_code=400, detail=f"参数错误: {e}")
    except Exception as e:
        logger.exception(f"Unexpected error in generate_opening_illustration: {e}")
        raise HTTPException(status_code=500, detail=f"生成开场插画失败: {e}")


@router.post("/opening-illustration/regenerate", response_model=OpeningIllustrationResponse)
async def regenerate_opening_illustration(
    req: RegenerateOpeningIllustrationRequest,
    db: Session = Depends(get_session),
    user: Optional[User] = Depends(get_current_user_optional),
):
    """
    基于用户输入重新生成开场故事插画

    使用当前插画作为参考，结合用户自定义提示词重新生成。
    保持场景和人物的一致性，同时应用用户的修改意见。
    """
    logger.info(f"Regenerating opening illustration for game {req.game_id}")

    # ★ 权限验证：必须登录
    if not user:
        raise HTTPException(status_code=401, detail="未登录")

    # ★ 权限验证：验证游戏归属
    verify_game_ownership(db, req.game_id, user)

    try:
        service = ImageService(db)
        image_model = await run_in_threadpool(
            service.regenerate_opening_illustration,
            game_id=req.game_id,
            story_text=req.story_text,
            character_settings=req.character_settings,
            player_name=req.player_name,
            player_image_id=req.player_image_id,
            user_prompt=req.user_prompt,
            current_illustration_id=req.current_illustration_id,
        )

        return OpeningIllustrationResponse(
            image_id=int(image_model.image_id),  # type: ignore[arg-type]
            game_id=int(image_model.game_id),  # type: ignore[arg-type]
            image_url=service.get_image_url(image_model),
            scene_description=image_model.metadata_json.get("scene_description", ""),
            prompt_used=str(image_model.prompt_text),  # type: ignore[arg-type]
            created_at=(image_model.created_at.isoformat() if image_model.created_at else None),
        )

    except ImageProviderServiceError as e:
        logger.warning(
            "Image provider failure: route=opening-illustration-regenerate code=%s category=%s trace_id=%s",
            e.code,
            e.category,
            e.provider_trace_id,
        )
        raise image_failure_http_exception(e)
    except ImageContentError as e:
        logger.warning(f"Content inspection failed for opening illustration: {e}")
        raise HTTPException(
            status_code=400,
            detail="重新生成插画时触发了内容安全审核。请尝试使用其他描述方式。",
        )
    except ImageWriteConflict as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ImageServiceError as e:
        logger.error(f"Opening illustration regeneration failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    except (ValueError, TypeError, KeyError) as e:
        logger.warning(f"Invalid data in regenerate_opening_illustration: {e}")
        raise HTTPException(status_code=400, detail=f"参数错误: {e}")
    except Exception as e:
        logger.exception(f"Unexpected error in regenerate_opening_illustration: {e}")
        raise HTTPException(status_code=500, detail=f"重新生成开场插画失败: {e}")


@router.post("/regenerate", response_model=ImageListResponse)
async def regenerate_image(
    req: RegenerateImageRequest,
    db: Session = Depends(get_session),
    user: Optional[int] = Depends(get_current_user_optional),
):
    """
    重新生成图片（保持人物一致性）

    基于用户反馈重新生成图片，使用主图作为参考保证人物一致
    """
    logger.info(f"Regenerating image: id={req.image_id}, feedback={req.feedback}")

    origin = _image_write_origin(db, req.image_id, user)

    try:
        service = ImageService(db)
        image_models = await run_in_threadpool(
            service.regenerate_image,
            image_id=req.image_id,
            feedback=req.feedback,
            new_description=req.new_description,
            expected_origin=origin,
        )

        return ImageListResponse(
            images=[
                ImageResponse(
                    image_id=int(img.image_id),  # type: ignore[arg-type]
                    game_id=int(img.game_id),  # type: ignore[arg-type]
                    image_type=str(img.image_type),  # type: ignore[arg-type]
                    entity_name=str(img.entity_name),  # type: ignore[arg-type]
                    entity_key=str(img.entity_key) if img.entity_key else None,  # type: ignore[arg-type]
                    image_url=service.get_image_url(img),
                    prompt_used=str(img.prompt_text),  # type: ignore[arg-type]
                    version=int(img.version),  # type: ignore[arg-type]
                    created_at=img.created_at.isoformat() if img.created_at else None,
                )
                for img in image_models
            ],
            total=len(image_models),
        )

    except ImageProviderServiceError as e:
        logger.warning(
            "Image provider failure: route=regenerate code=%s category=%s trace_id=%s",
            e.code,
            e.category,
            e.provider_trace_id,
        )
        raise image_failure_http_exception(e)
    except ImageContentError as e:
        # ★ 内容审核错误
        logger.warning(f"Content inspection failed in regenerate: {e}")
        raise HTTPException(
            status_code=400,
            detail="您的修改描述可能包含敏感内容，无法生成图片。请尝试使用其他描述方式，如：穿着简洁的衣服、换一套服装等。",
        )
    except ImageWriteConflict as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ImageServiceError as e:
        logger.error(f"Image regeneration failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    except (ValueError, TypeError, KeyError) as e:
        logger.warning(f"Invalid data in regenerate_image: {e}")
        raise HTTPException(status_code=400, detail=f"参数错误: {e}")
    except Exception as e:
        logger.exception(f"Unexpected error in regenerate_image: {e}")
        raise HTTPException(status_code=500, detail=f"图片重新生成失败: {e}")


@router.post("/regenerate-fresh", response_model=ImageListResponse)
async def regenerate_fresh_image(
    req: RegenerateFreshImageRequest,
    db: Session = Depends(get_session),
    user: Optional[int] = Depends(get_current_user_optional),
):
    """
    完全重新生成图片（抛弃历史修改）

    使用 DeepSeek 生成优化的 prompt，然后用 qwen-image-max 文生图
    不使用参考图片，完全从头生成
    """
    logger.info(
        f"Fresh regenerating image: id={req.image_id}, use_deepseek={req.use_deepseek_prompt}"
    )

    origin = _image_write_origin(db, req.image_id, user)

    try:
        service = ImageService(db)
        image_models = await run_in_threadpool(
            service.regenerate_fresh_image,
            image_id=req.image_id,
            use_deepseek_prompt=req.use_deepseek_prompt,
            expected_origin=origin,
        )

        return ImageListResponse(
            images=[
                ImageResponse(
                    image_id=int(img.image_id),  # type: ignore[arg-type]
                    game_id=int(img.game_id),  # type: ignore[arg-type]
                    image_type=str(img.image_type),  # type: ignore[arg-type]
                    entity_name=str(img.entity_name),  # type: ignore[arg-type]
                    entity_key=str(img.entity_key) if img.entity_key else None,  # type: ignore[arg-type]
                    image_url=service.get_image_url(img),
                    prompt_used=str(img.prompt_text),  # type: ignore[arg-type]
                    version=int(img.version),  # type: ignore[arg-type]
                    created_at=img.created_at.isoformat() if img.created_at else None,
                )
                for img in image_models
            ],
            total=len(image_models),
        )

    except ImageProviderServiceError as e:
        logger.warning(
            "Image provider failure: route=regenerate-fresh code=%s category=%s trace_id=%s",
            e.code,
            e.category,
            e.provider_trace_id,
        )
        raise image_failure_http_exception(e)
    except ImageContentError as e:
        # ★ 内容审核错误
        logger.warning(f"Content inspection failed in regenerate_fresh: {e}")
        raise HTTPException(
            status_code=400,
            detail="生成图片时触发了内容安全审核。请稍后重试，或尝试完全重新生成。",
        )
    except ImageWriteConflict as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ImageServiceError as e:
        logger.error(f"Fresh image regeneration failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    except (ValueError, TypeError, KeyError) as e:
        logger.warning(f"Invalid data in regenerate_fresh_image: {e}")
        raise HTTPException(status_code=400, detail=f"参数错误: {e}")
    except Exception as e:
        logger.exception(f"Unexpected error in regenerate_fresh_image: {e}")
        raise HTTPException(status_code=500, detail=f"完全重新生成失败: {e}")


# ★ 重要：具体路径必须在动态路径参数之前定义
# /game/{game_id} 和 /file/... 必须在 /{image_id} 之前


@router.get("/game/{game_id}", response_model=ImageListResponse)
async def get_game_images(
    game_id: int,
    image_type: Optional[str] = None,
    db: Session = Depends(get_session),
    user: Optional[User] = Depends(get_current_user_optional),
):
    """获取游戏的所有图片"""
    # ★ 权限验证：必须登录
    if not user:
        raise HTTPException(status_code=401, detail="未登录")

    # ★ 权限验证：验证游戏归属
    verify_game_ownership(db, game_id, user)  # user 已经是 user_id (int)

    service = ImageService(db)
    images = rewound_character_gallery(db, game_id) if image_type == "character" else None
    if images is None:
        images = service.get_all_images_for_game(game_id, image_type)

    return ImageListResponse(
        images=[
            ImageResponse(
                image_id=int(img.image_id),  # type: ignore[arg-type]
                game_id=int(img.game_id),  # type: ignore[arg-type]
                image_type=str(img.image_type),  # type: ignore[arg-type]
                entity_name=str(img.entity_name),  # type: ignore[arg-type]
                entity_key=str(img.entity_key) if img.entity_key else None,  # type: ignore[arg-type]
                image_url=service.get_image_url(img),
                prompt_used=str(img.prompt_text),  # type: ignore[arg-type]
                version=int(img.version),  # type: ignore[arg-type]
                created_at=img.created_at.isoformat() if img.created_at else None,
            )
            for img in images
        ],
        total=len(images),
    )


def _visible_gallery_file(
    db: Session, storage: ImageStorageService, game_id: int, user: int, relative: str,
) -> bool:
    """Match an active gallery URL, including shares between saves of the same owner."""
    directory = aliased(Game)
    expected_url = storage.get_image_url(relative, "local")
    candidates = (
        db.query(ImageModel.storage_path, ImageModel.storage_type)
        .join(Game, Game.game_id == ImageModel.game_id)
        .join(directory, directory.game_id == game_id)
        .filter(
            or_(directory.user_id == user, directory.user_id.is_(None)),
            or_(
                ImageModel.game_id == game_id,
                (directory.user_id == user) & (Game.user_id == user),
            ),
            ImageModel.is_active.is_(True),
            ImageModel.storage_path.endswith(relative, autoescape=True),
        )
    )
    # An old data/images root or a link can resolve to this file. Match the
    # URL the gallery publishes; sharing the bytes alone is not authorization.
    return any(
        (kind or storage.storage_type) == "local"
        and storage.get_image_url(str(path), "local") == expected_url
        for path, kind in candidates
    )


def _visible_scene_file(
    db: Session, storage: ImageStorageService, game_id: int, user: int, relative: str,
) -> bool:
    """Check the published URL and its source chapter, including relocated data/images roots."""
    candidates = (
        db.query(SceneImage)
        .join(Game, Game.game_id == SceneImage.game_id)
        .filter(
            SceneImage.game_id == game_id,
            or_(Game.user_id == user, Game.user_id.is_(None)),
            SceneImage.storage_type == "local",
            SceneImage.storage_path.endswith(relative, autoescape=True),
        )
        .populate_existing()
        .all()
    )
    if not candidates:
        return False
    expected_url = storage.get_image_url(relative, "local")
    view = _SceneReadView(db, game_id, user)
    return any(
        storage.get_image_url(str(scene.storage_path), "local") == expected_url and view.includes(scene)
        for scene in candidates
    )


@router.get("/file/{game_id}/{image_type}/{filename}")
async def get_image_file(
    game_id: int,
    image_type: str,
    filename: str,
    db: Session = Depends(get_session),
    user: int = Depends(get_current_user),  # C-02: 添加认证依赖
):
    """
    获取图片文件

    直接返回图片二进制数据，用于前端显示
    """
    # P0-安全修复（IDOR）：校验游戏归属权，防止任意登录用户越权读取他人游戏图片。
    # 必须放在 try 之前，否则 HTTPException 会被下方通用异常处理包成 500。
    verify_game_ownership(db, game_id, user)

    try:
        storage_service = ImageStorageService()

        # C-01: 路径遍历防护
        base_path = storage_service.local_path.resolve()
        link = storage_service.local_path / str(game_id) / image_type / filename
        requested_path = link.resolve()
        if not requested_path.is_relative_to(base_path):
            raise HTTPException(status_code=403, detail="Access denied")

        published = f"{game_id}/{image_type}/{filename}"
        visible = _visible_scene_file if image_type == "round_scene" else _visible_gallery_file
        if not visible(db, storage_service, game_id, user, published):
            raise HTTPException(status_code=404, detail="图片不存在")

        before = requested_path.stat()
        image_data = read_published_bytes(base_path, published)

        # 确定内容类型
        content_type = "image/png"
        if filename.endswith(".jpg") or filename.endswith(".jpeg"):
            content_type = "image/jpeg"
        elif filename.endswith(".webp"):
            content_type = "image/webp"
        elif filename.endswith(".gif"):
            content_type = "image/gif"

        # A redraw or a restore can retire a row while the file is being read.
        if not visible(db, storage_service, game_id, user, published):
            raise HTTPException(status_code=404, detail="图片不存在")
        # A gallery row can retain its URL while the underlying file or
        # symbolic link is replaced. Do not return bytes of the former file.
        after = link.stat()
        if (
            after.st_nlink != 1
            or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            or link.resolve() != requested_path
        ):
            raise HTTPException(status_code=404, detail="图片不存在")
        return Response(
            content=image_data,
            media_type=content_type,
            headers={"Cache-Control": "private, no-store"},
        )

    except HTTPException:
        raise
    except PublishedImageReadError as exc:
        logger.error("Failed to read local gallery file: %s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="读取图片失败") from exc
    except (FileNotFoundError, ImageStorageError, NotADirectoryError) as exc:
        raise HTTPException(status_code=404, detail="图片文件不存在") from exc
    except Exception as exc:
        logger.error("Failed to read local gallery file: %s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="读取图片失败") from exc


# ==================== 每轮场景插画 API ====================


@router.get("/scene/{game_id}/{round_number}")
async def get_round_scene_image(
    request: Request,
    game_id: int,
    round_number: int,
    week: int,  # ★ 必需：周数，防止返回错误的图片
    stage: Optional[str] = None,  # ★ 可选：指定阶段 (event/result)
    retry: bool = False,  # 仅显式用户操作可清除终态失败并重试
    lookup_only: bool = False,
    db: Session = Depends(get_session),
    user: Optional[int] = Depends(get_current_user_optional),
):
    """
    获取指定轮次的场景插画

    参数:
    - week: 必需，指定周数。防止返回其他周次的同轮次图片
    - stage: 可选，指定阶段 (event/result)。如果不指定，返回该轮次最新的插画

    - lookup_only: 历史回顾只查询已有插画，缺图返回 404

    默认在缺图时自动触发生成并返回 202 Accepted，前端可以轮询查询
    """

    # ★ 调试日志：检查认证信息
    cookie_token = request.cookies.get("auth_token") if request else None
    logger.info(
        f"[get_round_scene_image] game_id={game_id}, user={user}, has_cookie={cookie_token is not None}"
    )

    # ★ 权限验证：必须登录
    if not user:
        raise HTTPException(status_code=401, detail="未登录")

    # ★ 权限验证：验证游戏归属
    verify_game_ownership(db, game_id, user)

    # 查询场景插画 - week 现在是必需参数，总是加入过滤条件
    query = db.query(SceneImage).filter(
        SceneImage.game_id == game_id,
        SceneImage.round_number.in_(lookup_numbers(week, round_number)),
        SceneImage.week == week,  # ★ 必需：总是按周数过滤
    )

    if stage:
        query = query.filter(SceneImage.stage == stage)
    candidates = query.order_by(SceneImage.created_at.desc()).populate_existing().all()
    view = _SceneReadView(db, game_id, user)
    game_state = view.saved
    requested = week, round_number
    week, round_number = view.physical_slot(*requested)
    if view.pending and requested == view.pending.physical != view.pending.public:
        raise HTTPException(status_code=404, detail="该版本暂无场景插画")
    source = view.read_source(week, round_number)
    if source is None:
        raise HTTPException(status_code=404, detail="该版本暂无场景插画")
    scene_image = next(
        (row for row in candidates if row.round_number == round_number and source.includes(row)), None
    )

    if scene_image:
        # 构建图片URL
        storage_service = ImageStorageService()
        image_url = storage_service.get_image_url(
            str(scene_image.storage_path), str(scene_image.storage_type)  # type: ignore[arg-type]
        )

        return {
            "scene_id": scene_image.scene_id,
            "game_id": scene_image.game_id,
            **view.public_fields(week, round_number, scene_image.story_date, scene_image.day_index),
            "stage": scene_image.stage,  # ★ 返回 stage
            "image_url": image_url,
            "scene_description": scene_image.scene_description,
            "referenced_images": scene_image.referenced_images,
            "created_at": (scene_image.created_at.isoformat() if scene_image.created_at else None),
        }

    # Historical reads have no current story input and must not start generation.
    if lookup_only:
        raise HTTPException(status_code=404, detail="该轮次暂无场景插画")

    event_stage = stage or "result"
    source_key = source.key_for(event_stage)
    event_key = _get_event_key(game_id, week, round_number, event_stage, source_key)
    cached_failure: Optional[Dict[str, Any]] = None
    with _scene_image_state_lock:
        _prune_scene_image_cache_locked()
        cached_event = _scene_image_latest.get(event_key)
        if cached_event and cached_event.get("type") == "scene_image_failed":
            if retry and cached_event.get("code") != "image_content_rejected":
                _scene_image_latest.pop(event_key, None)
                _scene_image_published_at.pop(event_key, None)
            else:
                cached_failure = dict(cached_event)

    if cached_failure is not None and cached_failure.get("code") != "image_content_rejected":
        raise HTTPException(status_code=503, detail=_scene_failure_detail(cached_failure))

    # ★ 场景插画不存在，尝试自动触发生成
    logger.info(
        f"[get_round_scene_image] Scene image not found for game={game_id}, week={week}, "
        f"round={round_number}, stage={stage}. Triggering generation..."
    )

    current_event_data = game_state.get("current_event_data") or {}
    if not isinstance(current_event_data, dict):
        current_event_data = {}
    story_text = (
        current_event_data.get("event_description")
        or current_event_data.get("story_text")
        or game_state.get("last_round_full_story")
        or ""
    )
    timeline = game_state.get("timeline") or {}
    is_daily = isinstance(timeline, dict) and timeline.get("version") == 2
    if is_daily:
        story_text = source.story_text
    elif source.weekly:
        # The result view requests the just-completed round, after the
        # choice has advanced the counter and cleared current_event_data.
        slot: Optional[tuple[Any, Any]]
        if current_event_data:
            slot = weekly_scene_slot(game_state.get("week"), game_state.get("current_round"))
            if view.is_default_slot(week, round_number):
                slot = (week, round_number)
        else:
            previous = (game_state.get("round_history") or [{}])[-1]
            slot = weekly_scene_slot(previous.get("week"), previous.get("round")) if isinstance(previous, dict) else None
        if slot != (week, round_number):
            raise HTTPException(status_code=404, detail="该轮次暂无场景插画")
        story_text = source.text_for(event_stage)
    story_date = timeline.get("current_date") if is_daily else None
    day_index = timeline.get("day_index") if is_daily else None
    # A delayed request can arrive after a choice advances the day. Only the
    # current slot may be filled with the current event's text.
    if is_daily and (
        not isinstance(day_index, int) or requested != (day_index // 7, day_index)
    ):
        raise HTTPException(status_code=404, detail="该日期暂无场景插画")
    character_settings = game_state.get("character_settings") or {}
    if not isinstance(character_settings, dict):
        character_settings = {}
    identity = character_settings.get("identity") if isinstance(character_settings, dict) else {}
    player_name = (
        game_state.get("player_name")
        or (identity.get("name") if isinstance(identity, dict) else None)
        or "主角"
    )

    # 如果没有故事文本，无法生成插画，返回 404
    if not story_text:
        logger.warning(
            f"[get_round_scene_image] Cannot generate scene image: no story text available "
            f"for game={game_id}, week={week}, round={round_number}"
        )
        raise HTTPException(
            status_code=404,
            detail="该轮次场景插画尚未生成，且无法获取故事文本进行自动生成",
        )

    portrait = scene_portrait(db, game_id)
    player_image_id = int(portrait.image_id) if portrait is not None else None
    if cached_failure is not None:
        digest = _scene_input_digest(
            story_text, character_settings, player_name, player_image_id,
            db=db, game_id=game_id, week=week, round_number=round_number,
        )
        if cached_failure.get("_input_digest") == digest:
            raise HTTPException(status_code=422, detail=_scene_failure_detail(cached_failure))
        with _scene_image_state_lock:
            if _scene_image_latest.get(event_key) == cached_failure:
                _scene_image_latest.pop(event_key, None)
                _scene_image_published_at.pop(event_key, None)

    # ★ 后台触发生成
    try:
        generation_kwargs = dict(
            game_id=game_id,
            week=week,
            round_number=round_number,
            stage=event_stage,
            story_text=story_text,
            character_settings=character_settings,
            player_name=player_name,
        )
        if player_image_id is not None:
            generation_kwargs["player_image_id"] = player_image_id
        if is_daily:
            generation_kwargs.update(story_date=story_date, day_index=day_index)
        if source_key is not None:
            generation_kwargs["source_key"] = source_key
        _trigger_scene_generation_in_background(**generation_kwargs, owner_id=user)
        logger.info(
            f"[get_round_scene_image] Background generation triggered for "
            f"game={game_id}, week={week}, round={round_number}, stage={event_stage}"
        )
    except Exception as e:
        logger.error(f"[get_round_scene_image] Failed to trigger generation: {e}")
        # 触发失败，返回 404，让前端自己处理
        raise HTTPException(status_code=404, detail="该轮次场景插画尚未生成，自动触发生成失败")

    # 返回 202 Accepted，表示已接受生成请求
    raise HTTPException(status_code=202, detail="场景插画生成中，请稍后刷新查看")


@router.get("/scenes/{game_id}")
async def get_all_round_scene_images(
    request: Request,
    game_id: int,
    db: Session = Depends(get_session),
    user: Optional[int] = Depends(get_current_user_optional),
):
    """
    获取游戏的所有场景插画
    """

    # ★ 调试日志：检查认证信息
    cookie_token = request.cookies.get("auth_token") if request else None
    logger.info(
        f"[get_all_round_scene_images] game_id={game_id}, user={user}, has_cookie={cookie_token is not None}"
    )

    # ★ 权限验证：必须登录
    if not user:
        raise HTTPException(status_code=401, detail="未登录")

    # ★ 权限验证：验证游戏归属
    verify_game_ownership(db, game_id, user)

    # 查询所有场景插画
    scene_images = (
        db.query(SceneImage)
        .filter(SceneImage.game_id == game_id)
        .order_by(SceneImage.week, SceneImage.round_number)
        .populate_existing()
        .all()
    )
    view = _SceneReadView(db, game_id, user)
    scene_images = [row for row in scene_images if view.includes(row)]

    storage_service = ImageStorageService()

    return {
        "scenes": [
            {
                "scene_id": scene.scene_id,
                **view.public_fields(
                    int(scene.week), int(scene.round_number), scene.story_date, scene.day_index
                ),
                "stage": scene.stage,  # ★ 返回 stage
                "image_url": storage_service.get_image_url(
                    str(scene.storage_path), str(scene.storage_type)  # type: ignore[arg-type]
                ),
                "scene_description": scene.scene_description,
                "referenced_images": scene.referenced_images,
                "created_at": (scene.created_at.isoformat() if scene.created_at else None),
            }
            for scene in scene_images
        ],
        "total": len(scene_images),
    }


def _scene_guard(db: Session, game_id: int, user_id: int) -> SceneSourceGuard:
    """Re-read the owner session on each check. Loading a save replaces the loop."""
    def check(week: int, number: int, expected: SceneSource) -> SceneSource:
        view = _SceneReadView(db, game_id, user_id)
        visible = view.read_source(week, number)
        if view.is_default_slot(week, number):
            # The service saw the same partial snapshot without the verified load.
            # Recheck it before comparing the projected source on both sides of rendering.
            if expected != scene_source(view.saved, week, number, view.history):
                raise SceneVersionConflict()
            expected = view.source(week, number) or expected
        if visible is None or (visible != expected and not visible.migrated_from(expected)):
            raise SceneVersionConflict()
        return visible

    return check


def _resolve_scene_slot(
    view: _SceneReadView, week: Optional[int], number: int, date: Optional[str], index: Optional[int],
) -> tuple[Optional[int], int, Optional[str], Optional[int]]:
    """Translate the pending day only. Other entries keep their public slot."""
    pending = view.pending
    if pending and (week if week is not None else number // 7, number) == pending.public:
        if date not in (None, pending.story_date) or index not in (None, pending.day_index):
            raise SceneVersionConflict()
        return pending.physical[0], pending.physical[1], pending.story_date, pending.day_index
    if pending and (week, number) == pending.physical:
        raise SceneVersionConflict()
    return week, number, date, index


def _scene_response(
    view: _SceneReadView, service: ImageService, row: SceneImage,
    requested_week: Optional[int], requested_number: int,
) -> RoundSceneResponse:
    if not view.includes(row):
        raise SceneVersionConflict()
    fields = view.public_fields(
        int(row.week), int(row.round_number), getattr(row, "story_date", None), getattr(row, "day_index", None)
    )
    if fields["round_number"] != requested_number or requested_week not in (None, fields["week"]):
        raise SceneVersionConflict()
    return RoundSceneResponse(
        scene_id=int(row.scene_id),
        game_id=int(row.game_id),
        **fields,
        stage=row.stage,
        image_url=service.storage_service.get_image_url(str(row.storage_path), str(row.storage_type)),
        scene_description=row.scene_description or "",
        created_at=row.created_at.isoformat() if row.created_at else None,
    )


@router.post("/scene/generate", response_model=RoundSceneResponse)
async def generate_round_scene_image(
    req: GenerateRoundSceneRequest,
    db: Session = Depends(get_session),
    user: Optional[int] = Depends(get_current_user_optional),
):
    """
    自动生成每轮场景插画

    流程：
    1. 使用 DeepSeek 分析故事，选择场景
    2. 如果有玩家形象图片，使用图生图
    3. 否则使用文生图
    4. 保存到数据库

    如果该轮次的场景插画已存在，直接返回现有记录。
    """
    # ★ 权限验证：必须登录
    if not user:
        raise HTTPException(status_code=401, detail="未登录")

    # ★ 权限验证：验证游戏归属
    verify_game_ownership(db, req.game_id, user)

    service = ImageService(db)

    try:
        week, number, story_date, day_index = _resolve_scene_slot(
            _SceneReadView(db, req.game_id, user), req.week, req.round_number, req.story_date, req.day_index
        )
        scene_model = await run_in_threadpool(
            service.generate_round_scene_image,
            game_id=req.game_id,
            guard=_scene_guard(db, req.game_id, user),
            round_number=number,
            story_text=req.story_text,
            character_settings=req.character_settings,
            player_name=req.player_name,
            player_image_id=req.player_image_id,
            stage=req.stage,  # ★ 传递 stage 参数
            week=week,  # ★ 传递 week 参数
            story_date=story_date,
            day_index=day_index,
        )

        return _scene_response(
            _SceneReadView(db, req.game_id, user), service, scene_model, req.week, req.round_number,
        )

    except ImageProviderServiceError as e:
        logger.warning(
            "Image provider failure: route=scene-generate code=%s category=%s trace_id=%s",
            e.code,
            e.category,
            e.provider_trace_id,
        )
        raise image_failure_http_exception(e)
    except ImageContentError as e:
        logger.warning(f"Content inspection failed: {e}")
        raise HTTPException(status_code=400, detail=f"内容审核未通过: {e}")
    except SceneVersionConflict as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ImageServiceError as e:
        logger.error(f"Image service error: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    except (ValueError, TypeError, KeyError) as e:
        logger.warning(f"Invalid data in generate_round_scene_image: {e}")
        raise HTTPException(status_code=400, detail=f"参数错误: {e}")
    except Exception as e:
        logger.exception(f"Unexpected error in generate_round_scene_image: {e}")
        raise HTTPException(status_code=500, detail=f"生成场景插画失败: {e}")


@router.post("/scene/regenerate", response_model=RoundSceneResponse)
async def regenerate_round_scene_image(
    req: RegenerateRoundSceneRequest,
    db: Session = Depends(get_session),
    user: Optional[int] = Depends(get_current_user_optional),
):
    """
    基于用户输入重新生成每轮场景插画

    流程：
    1. 使用 DeepSeek 分析故事，选择场景
    2. 结合用户自定义提示词
    3. 使用当前场景插画作为参考（保持场景一致性）
    4. 如果有玩家形象图片，也作为参考
    5. 保存新图片到数据库
    """
    # ★ 权限验证：必须登录
    if not user:
        raise HTTPException(status_code=401, detail="未登录")

    # ★ 权限验证：验证游戏归属
    verify_game_ownership(db, req.game_id, user)

    service = ImageService(db)

    try:
        week, number, story_date, day_index = _resolve_scene_slot(
            _SceneReadView(db, req.game_id, user), None, req.round_number, req.story_date, req.day_index
        )
        scene_model = await run_in_threadpool(
            service.regenerate_round_scene_image,
            game_id=req.game_id,
            guard=_scene_guard(db, req.game_id, user),
            round_number=number,
            story_text=req.story_text,
            character_settings=req.character_settings,
            player_name=req.player_name,
            user_prompt=req.user_prompt,
            current_scene_id=req.current_scene_id,
            day_index=day_index,
            story_date=story_date,
            player_image_id=req.player_image_id,
        )

        return _scene_response(
            _SceneReadView(db, req.game_id, user), service, scene_model, None, req.round_number,
        )

    except ImageProviderServiceError as e:
        logger.warning(
            "Image provider failure: route=scene-regenerate code=%s category=%s trace_id=%s",
            e.code,
            e.category,
            e.provider_trace_id,
        )
        raise image_failure_http_exception(e)
    except ImageContentError as e:
        logger.warning(f"Content inspection failed: {e}")
        raise HTTPException(status_code=400, detail=f"内容审核未通过: {e}")
    except (SceneRedrawConflict, SceneVersionConflict) as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ImageServiceError as e:
        logger.error(f"Image service error: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    except (ValueError, TypeError, KeyError) as e:
        logger.warning(f"Invalid data in regenerate_round_scene_image: {e}")
        raise HTTPException(status_code=400, detail=f"参数错误: {e}")
    except Exception as e:
        logger.exception(f"Unexpected error in regenerate_round_scene_image: {e}")
        raise HTTPException(status_code=500, detail=f"重新生成场景插画失败: {e}")


# 动态路径参数放在最后
@router.get("/{image_id}", response_model=ImageResponse)
async def get_image(
    image_id: int,
    db: Session = Depends(get_session),
    user: int = Depends(get_current_user),
):
    """仅返回当前用户图库中仍可见的图片。"""
    image_model = verify_image_ownership(db, image_id, user)
    if not image_model.is_active:
        raise HTTPException(status_code=404, detail="图片不存在")

    service = ImageService(db)
    return ImageResponse(
        image_id=int(image_model.image_id),  # type: ignore[arg-type]
        game_id=int(image_model.game_id),  # type: ignore[arg-type]
        image_type=str(image_model.image_type),  # type: ignore[arg-type]
        entity_name=str(image_model.entity_name),  # type: ignore[arg-type]
        entity_key=str(image_model.entity_key) if image_model.entity_key else None,  # type: ignore[arg-type]
        image_url=service.get_image_url(image_model),
        prompt_used=str(image_model.prompt_text),  # type: ignore[arg-type]
        version=int(image_model.version),  # type: ignore[arg-type]
        created_at=(image_model.created_at.isoformat() if image_model.created_at else None),
    )


@router.delete("/{image_id}", response_model=MessageResponse)
async def delete_image(
    image_id: int,
    db: Session = Depends(get_session),
    user: Optional[int] = Depends(get_current_user_optional),
):
    """删除图片（软删除，标记为不活跃）"""
    origin = _image_write_origin(db, image_id, user)
    locked = lock_image_game(db, origin.image.game_id)
    image_model = origin.reload(db, for_update=True) if locked else None
    if image_model is None:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(ImageWriteConflict()))

    # 软删除
    image_model.is_active = False  # type: ignore[assignment]
    db.commit()

    return MessageResponse(message="图片已删除", success=True)


# ==================== 后台场景插画生成辅助函数 ====================


def _trigger_scene_generation_in_background(
    game_id: int,
    week: int,
    round_number: int,
    stage: str,
    story_text: str,
    character_settings: dict,
    player_name: str,
    story_date: Optional[str] = None,
    day_index: Optional[int] = None,
    player_image_id: Optional[int] = None,
    source_key: Optional[str] = None,
    owner_id: Optional[int] = None,
) -> None:
    """
    在后台线程中触发场景插画生成

    Args:
        game_id: 游戏ID
        week: 周数
        round_number: 轮次
        stage: 阶段 (event/result)
        story_text: 故事文本
        character_settings: 角色设定
        player_name: 玩家名称
    """
    key = _get_event_key(game_id, week, round_number, stage, source_key)
    source_fields = {"_source_key": source_key} if source_key is not None else {}
    with _scene_image_state_lock:
        if key in _scene_image_inflight:
            return
        _scene_image_inflight.add(key)

    def release() -> None:
        with _scene_image_state_lock:
            _scene_image_inflight.discard(key)

    def generate_in_thread():
        try:
            from src.database.models import SessionLocal

            # 创建新的数据库会话（在线程中）
            db = SessionLocal()

            try:
                week_display = f"第{week + 1}周" if week is not None else "未知周"
                logger.info(
                    f"[Background Generation] Starting scene generation for "
                    f"game={game_id}, {week_display}, round={round_number}, stage={stage}"
                )

                service = ImageService(db)
                generation_kwargs = dict(
                    game_id=game_id,
                    round_number=round_number,
                    story_text=story_text,
                    character_settings=character_settings,
                    player_name=player_name,
                    stage=stage,
                    week=week,
                )
                if player_image_id is not None:
                    generation_kwargs["player_image_id"] = player_image_id
                if story_date is not None or day_index is not None:
                    generation_kwargs.update(story_date=story_date, day_index=day_index)
                if source_key is not None:
                    generation_kwargs["source_key"] = source_key
                if owner_id is not None:
                    generation_kwargs["guard"] = _scene_guard(db, game_id, owner_id)
                scene_image = service.generate_round_scene_image(**generation_kwargs)

                if scene_image:
                    image_url = ImageStorageService().get_image_url(
                        str(scene_image.storage_path),
                        str(scene_image.storage_type),
                    )
                    _publish_scene_image_event(
                        {
                            **source_fields,
                            "_storage_path": str(scene_image.storage_path),
                            "type": "scene_image_ready",
                            "game_id": game_id,
                            "round_number": round_number,
                            "week": week,
                            "stage": stage,
                            "scene_id": scene_image.scene_id,
                            "image_url": image_url,
                            "scene_description": scene_image.scene_description,
                            "timestamp": datetime.utcnow().isoformat(),
                        }
                    )
                    logger.info(
                        f"[Background Generation] Scene generated successfully: "
                        f"scene_id={scene_image.scene_id}, game={game_id}, {week_display}, "
                        f"round={round_number}, stage={stage}"
                    )
                else:
                    logger.warning(
                        f"[Background Generation] Scene generation returned None: "
                        f"game={game_id}, {week_display}, round={round_number}, stage={stage}"
                    )

            except SceneVersionConflict:
                logger.info("Scene generation superseded game=%s week=%s round=%s", game_id, week, round_number)
            except ImageProviderServiceError as e:
                failure = public_image_failure(e)
                if e.code == "image_content_rejected":
                    failure["player_image_id"] = player_image_id
                    failure["_input_digest"] = _scene_input_digest(
                        story_text, character_settings, player_name, player_image_id,
                        db=db, game_id=game_id, week=week, round_number=round_number,
                    )
                _publish_scene_image_event(
                    {
                        **source_fields,
                        "type": "scene_image_failed",
                        "game_id": game_id,
                        "round_number": round_number,
                        "week": week,
                        "stage": stage,
                        **failure,
                        "timestamp": datetime.utcnow().isoformat(),
                    }
                )
                logger.warning(
                    "[Background Generation] Provider failure: code=%s category=%s "
                    "trace_id=%s game=%s week=%s round=%s stage=%s",
                    e.code,
                    e.category,
                    e.provider_trace_id,
                    game_id,
                    week,
                    round_number,
                    stage,
                )
            except Exception:
                _publish_scene_image_event(
                    {
                        **source_fields,
                        "type": "scene_image_failed",
                        "game_id": game_id,
                        "round_number": round_number,
                        "week": week,
                        "stage": stage,
                        "code": "image_generation_failed",
                        "message": "场景插画生成失败，请稍后重试",
                        "retryable": True,
                        "timestamp": datetime.utcnow().isoformat(),
                    }
                )
                logger.exception(
                    "[Background Generation] Unexpected error in thread: "
                    "game=%s week=%s round=%s stage=%s",
                    game_id,
                    week,
                    round_number,
                    stage,
                )
            finally:
                db.close()
        except Exception as e:
            logger.exception(f"[Background Generation] Failed to setup generation: {e}")
        finally:
            release()

    # 启动后台线程
    try:
        thread = threading.Thread(
            target=bind_current_context(generate_in_thread),
            name=f"scene-gen-{game_id}-{week}-{round_number}-{stage}",
            daemon=True,
        )
        thread.start()
        logger.info(
            f"[Background Generation] Thread started for game={game_id}, week={week}, "
            f"round={round_number}, stage={stage}"
        )
    except Exception as e:
        release()
        logger.exception(f"[Background Generation] Failed to start thread: {e}")
        raise

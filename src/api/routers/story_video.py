"""Member-only story video previews."""

import os
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from config.feature_flags import get_feature
from src.api.deps import get_current_user, get_session
from src.database.models import Game, GameState, StoryVideoJob, User
from src.services.minimax_story_video_provider import MiniMaxStoryVideoProvider, StoryVideoProviderError, video_api_key

router = APIRouter()


class StoryVideoRequest(BaseModel):
    event_id: str = Field(min_length=1, max_length=100)
    revision: int = Field(ge=1)


class StoryVideoJobResponse(StoryVideoRequest):
    status: Literal["submitting", "processing", "ready", "failed"]
    story_date: str
    playback_url: Optional[str] = None


class StoryVideoResponse(BaseModel):
    member: bool
    enabled: bool
    daily_limit_reached: bool = False
    job: Optional[StoryVideoJobResponse] = None


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _quota_day() -> str:
    return (_now() + timedelta(hours=8)).date().isoformat()


def _access(db: Session, game_id: int, user_id: int) -> tuple[Game, bool, str]:
    game = db.query(Game).filter_by(game_id=game_id, user_id=user_id).first()
    if game is None:
        raise HTTPException(404, "找不到此故事")
    user = db.get(User, user_id)
    member_ids = {value.strip() for value in os.getenv("STORY_VIDEO_MEMBER_PUBLIC_IDS", "").split(",")}
    member = user is not None and bool(user.public_id) and user.public_id in member_ids
    return game, member, video_api_key()


def _quota_used(db: Session, user_id: int, quota_day: str) -> bool:
    return db.query(StoryVideoJob.job_id).filter_by(user_id=user_id, quota_day=quota_day).first() is not None


def _job_response(job: StoryVideoJob, api_key: str, *, resolve_playback: bool = False) -> StoryVideoJobResponse:
    url = job.playback_url
    if job.file_id and resolve_playback and job.status == "ready" and api_key:
        try:
            url = MiniMaxStoryVideoProvider(api_key).playback_url(job.file_id)
        except StoryVideoProviderError:
            pass
    status = job.status
    if status == "submitting" and job.created_at < _now() - timedelta(minutes=2):
        status = "failed"
    return StoryVideoJobResponse(
        event_id=job.event_id, revision=job.revision, status=status,
        story_date=job.story_date, playback_url=url,
    )


def _refresh(db: Session, job: StoryVideoJob, api_key: str) -> None:
    now = _now()
    claimed = (
        db.query(StoryVideoJob)
        .filter(
            StoryVideoJob.job_id == job.job_id,
            StoryVideoJob.status == job.status,
            or_(StoryVideoJob.next_check_at.is_(None), StoryVideoJob.next_check_at <= now),
        )
        .update({StoryVideoJob.next_check_at: now + timedelta(seconds=15)}, synchronize_session=False)
    )
    db.commit()
    if not claimed:
        return
    try:
        provider = MiniMaxStoryVideoProvider(api_key)
        if job.provider_model == "MiniMax-H3":
            status, url = provider.query_h3(job.task_id)
            if url:
                job.playback_url = url
        else:
            status, file_id = provider.query_legacy(job.task_id)
            job.file_id = file_id
    except StoryVideoProviderError:
        return
    if status != "processing":
        job.status = status
        db.commit()


@router.get("/{game_id}", response_model=StoryVideoResponse)
def get_story_video(
    game_id: int,
    response: Response,
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> StoryVideoResponse:
    response.headers["Cache-Control"] = "private, no-store"
    _, member, api_key = _access(db, game_id, user_id)
    if not member or not get_feature("story_video"):
        return StoryVideoResponse(member=member, enabled=False)
    job = (
        db.query(StoryVideoJob).filter_by(game_id=game_id, user_id=user_id)
        .order_by(StoryVideoJob.job_id.desc()).first()
    )
    if job is not None and api_key:
        renew_url = job.status == "ready" and job.provider_model == "MiniMax-H3" and job.created_at >= _now() - timedelta(days=7)
        if job.status == "processing" or renew_url:
            _refresh(db, job, api_key)
    return StoryVideoResponse(
        member=True,
        enabled=bool(api_key),
        daily_limit_reached=_quota_used(db, user_id, _quota_day()),
        job=_job_response(job, api_key, resolve_playback=True) if job is not None else None,
    )


@router.post("/{game_id}", response_model=StoryVideoResponse)
def create_story_video(
    game_id: int,
    request: StoryVideoRequest,
    response: Response,
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> StoryVideoResponse:
    response.headers["Cache-Control"] = "private, no-store"
    game, member, api_key = _access(db, game_id, user_id)
    if not member:
        raise HTTPException(403, "故事短片是会员功能")
    if not get_feature("story_video") or not api_key:
        raise HTTPException(503, "短片生成暂不可用")

    snapshot = db.query(GameState).filter_by(game_id=game_id).order_by(GameState.state_id.desc()).first()
    state = (snapshot.state_json if snapshot is not None else game.initial_state) or {}
    event = state.get("current_event_data") or {}
    story = event.get("event_description")
    story_date = (state.get("timeline") or {}).get("current_date")
    if (
        event.get("event_id") != request.event_id or event.get("revision", 1) != request.revision
        or not story_date or not isinstance(story, str) or not story.strip()
        or not event.get("options")
    ):
        raise HTTPException(409, "剧情已更新或尚未保存，请刷新故事后再试")

    scene_jobs = db.query(StoryVideoJob).filter_by(
        user_id=user_id, game_id=game_id, event_id=request.event_id, revision=request.revision,
    )
    quota_day = _quota_day()
    job = scene_jobs.first()
    if job is None:
        job = StoryVideoJob(
            user_id=user_id, game_id=game_id, event_id=request.event_id,
            revision=request.revision, story_date=story_date, quota_day=quota_day, status="submitting",
            provider_model="MiniMax-H3",
        )
        db.add(job)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            job = scene_jobs.first()
            if job is None:
                if _quota_used(db, user_id, quota_day):
                    raise HTTPException(429, "今日的短片生成额度已用完")
                raise
        else:
            # Reserve the allowance before contacting the paid API, even if
            # the provider accepts a submission whose response is interrupted.
            try:
                job.task_id = MiniMaxStoryVideoProvider(api_key).submit(story)
                job.status = "processing"
            except StoryVideoProviderError:
                job.status = "failed"
            db.commit()

    return StoryVideoResponse(
        member=True,
        enabled=True,
        daily_limit_reached=_quota_used(db, user_id, quota_day),
        job=_job_response(job, api_key, resolve_playback=True),
    )

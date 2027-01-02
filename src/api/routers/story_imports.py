"""A single member-only entrance. Finished stories use /api/games like any other save."""

import hashlib
import json
import re
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.api.deps import get_current_user, get_session
from src.api.services.chapter_access import quota_error
from src.database.models import StoryImportJob as Job
from src.services import membership
from src.services.story_import import jobs
from src.services.story_import.source import MAX_BYTES, ImportProblem
from src.services.story_import.web import validate_url

router = APIRouter()


class ImportStatus(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    job_id: str
    status: str
    game_id: Optional[int]
    message: str
    retryable: bool


class ImportAccess(BaseModel):
    available: bool
    job: Optional[ImportStatus]
    remaining: Optional[int] = None


def _member(user_id: int = Depends(get_current_user), db: Session = Depends(get_session)) -> int:
    if not jobs.available(db, user_id):
        raise HTTPException(403, "导入故事仅向已开通此功能的会员开放。")
    return user_id


def _owned(db: Session, uid: int, key: str, *, lock: bool = False) -> Job:
    query = db.query(Job).filter(Job.user_id == uid, Job.job_id == key)
    if lock:
        # Acquire the writer before reading status, including on SQLite.
        query.update({Job.updated_at: Job.updated_at}, synchronize_session=False)
    job = query.one_or_none()
    if job is None or (not job.game_id and job.created_at <= datetime.utcnow() - jobs.TTL):
        raise HTTPException(404, "导入记录不存在或已过期。")
    return job


@router.get("")
def access(
    user_id: int = Depends(get_current_user), db: Session = Depends(get_session)
) -> ImportAccess:
    if not jobs.available(db, user_id):
        return ImportAccess(available=False, job=None)
    job = (
        db.query(Job)
        .filter(
            Job.user_id == user_id,
            Job.status != "cancelled",
            Job.created_at > datetime.utcnow() - jobs.TTL,
        )
        .order_by(Job.created_at.desc())
        .first()
    )
    return ImportAccess(
        available=True,
        job=ImportStatus.model_validate(job) if job else None,
        remaining=membership.status(db, user_id).remaining,
    )


async def _input(request: Request) -> tuple[bool, bytes]:
    mime = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if mime not in ("application/pdf", "application/json"):
        raise HTTPException(415, "请填写章节链接或选择 PDF。")
    pdf = mime == "application/pdf"
    limit = MAX_BYTES if pdf else 8192
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413, "PDF 不能超过 10 MB。" if pdf else "章节链接过长。")
        body.extend(chunk)
    if pdf:
        if not body.startswith(b"%PDF-"):
            raise HTTPException(422, "请上传有效的 PDF。")
        return True, bytes(body)
    try:
        data = json.loads(body)
        if isinstance(data, dict) and isinstance(data.get("url"), str):
            return False, validate_url(data["url"].strip()).encode()
    except (ValueError, ImportProblem, RecursionError):
        pass
    raise HTTPException(422, "请填写公开的 HTTPS 故事章节链接。")


def _claim(db: Session, job: Job) -> ImportStatus:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "已有导入在进行，请查看进度。") from None
    status = ImportStatus.model_validate(job)
    jobs.schedule(job.job_id)
    return status


@router.post("", status_code=202)
async def start(
    request: Request, user_id: int = Depends(_member), db: Session = Depends(get_session)
) -> ImportStatus:
    key = request.headers.get("X-Import-Id", "")
    if not re.fullmatch("[0-9a-f]{32}", key):
        raise HTTPException(422, "请刷新后重新提交。")
    # Release the membership lookup's connection while streaming a slow upload.
    db.rollback()
    pdf, source = await _input(request)
    if not jobs.available(db, user_id):
        raise HTTPException(403, "导入权限已变更。")
    digest = hashlib.sha256(source).hexdigest()
    existing = db.get(Job, key)
    if existing:
        if existing.user_id != user_id or existing.request_digest != digest:
            raise HTTPException(409, "请重新提交。")
        return ImportStatus.model_validate(existing)
    # Reading an existing receipt is free even if it used the last chapter.
    if not membership.can_generate(db, user_id):
        raise quota_error()
    job = Job(
        job_id=key,
        user_id=user_id,
        active_user=user_id,
        status="reading",
        request_digest=digest,
        pdf=pdf,
        source=source,
    )
    db.add(job)
    return _claim(db, job)


@router.get("/{job_id}")
def status(
    job_id: str, user_id: int = Depends(_member), db: Session = Depends(get_session)
) -> ImportStatus:
    return ImportStatus.model_validate(_owned(db, user_id, job_id))


@router.post("/{job_id}/retry", status_code=202)
def retry(
    job_id: str, user_id: int = Depends(_member), db: Session = Depends(get_session)
) -> ImportStatus:
    job = _owned(db, user_id, job_id, lock=True)
    if job.status != "failed" or not job.retryable or not job.checkpoint:
        raise HTTPException(409, "当前任务无法重试。")
    if not membership.can_generate(db, user_id):
        raise quota_error()
    job.status = "writing" if "settings" in job.checkpoint else "analyzing"
    job.active_user = user_id
    job.message, job.retryable = "", False
    return _claim(db, job)


@router.delete("/{job_id}")
def cancel(
    job_id: str, user_id: int = Depends(_member), db: Session = Depends(get_session)
) -> ImportStatus:
    job = _owned(db, user_id, job_id, lock=True)
    if job.status != "completed":
        jobs.discard(job)
        db.commit()
    return ImportStatus.model_validate(job)

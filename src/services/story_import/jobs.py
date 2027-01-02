"""Single-flight private preparation, followed by one atomic ordinary game save."""

import asyncio
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Any, Optional
from uuid import uuid4

from sqlalchemy import or_
from sqlalchemy.orm import Session

from src.ai.client import AIClient
from src.database.models import Game, GameState, SessionLocal, StoryArchive
from src.database.models import StoryImportJob as Job
from src.database.models import User
from src.game.state import PlayerState
from src.services import membership
from src.services.collection_image_jobs import ImageCommand, submit_image

from .narrative import analyze, write_opening
from .source import Chapter, ImportProblem, read_pdf
from .web import read_web

logger = logging.getLogger(__name__)
TTL = timedelta(hours=24)
LEASE = timedelta(minutes=12)
BUSY = ("reading", "analyzing", "writing")
_pool: Optional[ThreadPoolExecutor] = None
_lock = threading.Lock()
_scheduled: set[str] = set()


class Stopped(Exception):
    """Cancellation or a different worker owns the job."""


class Revoked(Exception):
    """The independent allowlist no longer grants this account access."""


def available(db: Session, user_id: int) -> bool:
    members = {
        s.strip() for s in os.getenv("STORY_IMPORT_MEMBER_PUBLIC_IDS", "").split(",") if s.strip()
    }
    if not members:
        return False
    public_id = db.query(User.public_id).filter(User.user_id == user_id).scalar()
    return bool(public_id and public_id in members)


def _guard(db: Session, job_id: str, token: str, *, verify: bool = True) -> Job:
    # A conditional write serializes with cancel on both PostgreSQL and SQLite.
    changed = (
        db.query(Job)
        .filter(
            Job.job_id == job_id,
            Job.lease == token,
            Job.status.in_(BUSY),
            Job.created_at > datetime.utcnow() - TTL,
        )
        .update({Job.updated_at: datetime.utcnow()}, synchronize_session=False)
    )
    if not changed:
        raise Stopped
    job = db.get(Job, job_id)
    if job is None:
        raise Stopped
    if verify and not available(db, job.user_id):
        raise Revoked
    if verify and not membership.can_generate(db, job.user_id):
        raise membership.QuotaExhausted()
    return job


def discard(job: Job) -> None:
    job.status = "cancelled"
    job.lease = None
    job.active_user = None
    job.checkpoint = None
    job.source = None
    job.message = ""
    job.retryable = False


def _save(db: Session, job: Job, draft: dict[str, Any], saved: dict[str, Any]) -> None:
    game = Game(
        user_id=job.user_id,
        initial_state=saved,
        is_public=False,
        language=draft["language"],
        narrative_style_id=saved.get("narrative_style_id"),
        constraint_level=saved["constraint_level"],
    )
    db.add(game)
    db.flush()
    game_id = int(game.game_id)
    # Only the first playable continuation is new. The imported chapters are
    # private history. Debit and save commit together, including after retries.
    membership.publish_chapter(db, game_id, saved["current_event_data"]["event_id"])
    db.add(GameState(game_id=game_id, week=saved["week"], age=saved["age"], state_json=saved))
    names = [saved["player_name"], *(p["name"] for p in draft["profile"]["people"])]
    artwork = [
        {"kind": kind, "name": name, "id": uuid4().hex}
        for kind, entities in (
            ("character", dict.fromkeys(names)),
            ("landmark", saved["landmarks"]),
        )
        for name in entities
    ]
    db.add(
        StoryArchive(
            game_id=game_id, chapters=draft["chapters"], carry=draft["carry"], artwork=artwork
        )
    )
    job.game_id = game_id
    job.status = "completed"
    job.active_user = None
    job.lease = None
    job.source = None
    job.checkpoint = None
    job.retryable = False


def _prepare(job_id: str, token: str) -> None:
    def check() -> None:
        with SessionLocal.begin() as db:
            _guard(db, job_id, token)

    with SessionLocal.begin() as db:
        job = _guard(db, job_id, token)
        raw, pdf, checkpoint = job.source, job.pdf, job.checkpoint
    if not checkpoint:
        if not raw:
            raise ImportProblem("请重新提交原稿。")
        chapters = read_pdf(raw) if pdf else read_web(raw.decode(), check=check)
        checkpoint = {"chapters": [asdict(chapter) for chapter in chapters]}
        with SessionLocal.begin() as db:
            job = _guard(db, job_id, token)
            job.checkpoint, job.source, job.status = checkpoint, None, "analyzing"

    client = AIClient()
    if "settings" not in checkpoint:
        draft = analyze(
            [Chapter(**part) for part in checkpoint["chapters"]],
            client=client,
            pdf=pdf,
            check=check,
        )
        with SessionLocal.begin() as db:
            job = _guard(db, job_id, token)
            job.checkpoint, job.status = draft, "writing"
    else:
        draft = checkpoint
    saved = write_opening(draft, client=client, check=check)
    with SessionLocal.begin() as db:
        _save(db, _guard(db, job_id, token), draft, saved)


def run(job_id: str) -> None:
    token = uuid4().hex
    with SessionLocal.begin() as db:
        if (
            not db.query(Job)
            .filter(
                Job.job_id == job_id,
                Job.status.in_(BUSY),
                or_(Job.lease.is_(None), Job.updated_at < datetime.utcnow() - LEASE),
            )
            .update(
                {Job.lease: token, Job.updated_at: datetime.utcnow()}, synchronize_session=False
            )
        ):
            return
    try:
        _prepare(job_id, token)
    except Stopped:
        return
    except Exception as exc:
        # Neither provider responses, untrusted text, URLs nor SQL values go to the log.
        logger.warning("Story preparation stopped (%s)", type(exc).__name__)
        try:
            with SessionLocal.begin() as db:
                job = _guard(db, job_id, token, verify=False)
                if isinstance(exc, Revoked) or not available(db, job.user_id):
                    discard(job)
                    return
                job.status = "failed"
                job.message = (
                    str(exc)
                    if isinstance(exc, (ImportProblem, membership.QuotaExhausted))
                    else "暂时没能完成导入，请稍后重试。"
                )
                job.retryable = job.checkpoint is not None
                job.lease = None
                job.source = None
                job.active_user = None
        except Stopped:
            return


def schedule(job_id: str) -> None:
    global _pool

    def worker() -> None:
        try:
            run(job_id)
        except Exception as exc:
            logger.error("Story worker interrupted (%s)", type(exc).__name__)
        finally:
            with _lock:
                _scheduled.discard(job_id)

    with _lock:
        if job_id in _scheduled:
            return
        if _pool is None:
            _pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="story-reader")
        _scheduled.add(job_id)
        _pool.submit(worker)


def recover() -> None:
    with SessionLocal.begin() as db:
        db.query(Job).filter(
            Job.game_id.is_(None), Job.created_at <= datetime.utcnow() - TTL
        ).delete(
            synchronize_session=False,
        )
        pending = (
            db.query(Job.job_id)
            .filter(
                Job.status.in_(BUSY),
                or_(Job.lease.is_(None), Job.updated_at < datetime.utcnow() - LEASE),
            )
            .limit(16)
            .all()
        )
    for (job_id,) in pending:
        schedule(job_id)


async def maintain() -> None:
    while True:
        try:
            await asyncio.to_thread(recover)
        except Exception as exc:
            logger.warning("Story job recovery interrupted (%s)", type(exc).__name__)
        await asyncio.sleep(60)


def shutdown() -> None:
    global _pool
    with _lock:
        if _pool:
            _pool.shutdown(wait=False)
            _pool = None


def enqueue_artwork(game_id: int, user_id: int, state: PlayerState) -> None:
    """Only an activated live game can submit existing collection jobs. IDs survive reload."""
    try:
        with SessionLocal() as db:
            archive = db.get(StoryArchive, game_id)
            if not archive or not archive.artwork:
                return
            remaining = []
            for image in archive.artwork:
                try:
                    command = ImageCommand(game_id, user_id, image["kind"], image["name"])
                    submit_image(db, command, image["id"], state)
                except Exception as exc:
                    db.rollback()
                    logger.warning("Deferred story artwork (%s)", type(exc).__name__)
                    remaining.append(image)
            archive.artwork = remaining
            db.commit()
    except Exception as exc:
        logger.warning("Story artwork queue interrupted (%s)", type(exc).__name__)

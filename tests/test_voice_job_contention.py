"""Contend real voice worker writes using a separate SQLite connection."""

import sqlite3

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from src.database.models import GeneratedVoiceAsset, VoiceReadingJob
from src.services import story_voice_reading as reading
from src.services.story_voice_repository import StoryVoiceReadingRepository
from tests.test_story_voice_recovery import SceneProvider, request, voice_db as _voice_db

voice_db = _voice_db
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("boundary", ["heartbeat", "segment", "chapter"])
def test_contention_retries_only_the_short_write(voice_db, monkeypatch, boundary):
    with voice_db() as db:
        bind = db.get_bind()
    clock = [100.0]
    monkeypatch.setattr(reading, "monotonic", lambda: clock[0], raising=False)
    worker = create_engine(bind.url, connect_args={"timeout": 0.03})
    conflicts = []
    holding = False

    with bind.connect() as writer, Session(worker, expire_on_commit=False) as db:

        def block_next_write():
            nonlocal holding
            writer.exec_driver_sql("BEGIN IMMEDIATE")
            holding = True

        @event.listens_for(worker, "handle_error")
        def release_after_two_busy_attempts(ctx):
            if holding and isinstance(ctx.original_exception, sqlite3.OperationalError):
                conflicts.append(ctx.original_exception.sqlite_errorcode)
                if len(conflicts) == 2:
                    writer.rollback()

        class Busy(SceneProvider):
            fail_scene = False

            def synthesize_scene(self, context, voice_id, speed, on_progress=None):
                audio = super().synthesize_scene(context, voice_id, speed, on_progress)
                if len(self.calls) == 2 and boundary == "heartbeat":
                    clock[0] += 6
                    block_next_write()
                    on_progress()
                    assert not db.in_transaction()
                if len(self.calls) == 2 and boundary == "segment":
                    block_next_write()
                return audio

            def assemble_scenes(self, paths, context, voice_id, speed, on_progress=None):
                audio = super().assemble_scenes(paths, context, voice_id, speed, on_progress)
                if boundary == "chapter":
                    block_next_write()
                return audio

        provider = Busy()
        service = reading.StoryVoiceReadingService(
            StoryVoiceReadingRepository(db), provider=provider
        )
        job_id = service.request_reading(1, request()).job_id
        result = service.process_job(1, job_id)
        assert conflicts == [sqlite3.SQLITE_BUSY] * 2
        assert result.status == "ready"
        assert [segment.status for segment in result.segments] == ["ready"] * 3
        assert provider.calls == request().context.text.split("\n\n")
    worker.dispose()
    with voice_db() as reader:
        job = reader.get(VoiceReadingJob, job_id)
        assert job.asset_id is not None
        assert reader.query(GeneratedVoiceAsset).count() == 4


def test_rapid_audio_progress_does_not_write_on_every_ffmpeg_callback(voice_db, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(reading, "monotonic", lambda: clock[0], raising=False)

    class FrequentProgress(SceneProvider):
        fail_scene = False

        def synthesize_scene(self, context, voice_id, speed, on_progress=None):
            changes = []
            for step in range(31):
                clock[0] += 0.25
                on_progress()
                with voice_db() as reader:
                    changes.append(reader.get(VoiceReadingJob, job_id).updated_at)
            assert len(set(changes)) == 2
            return super().synthesize_scene(context, voice_id, speed, on_progress)

    with voice_db() as db:
        service = reading.StoryVoiceReadingService(
            StoryVoiceReadingRepository(db), provider=FrequentProgress()
        )
        job_id = service.request_reading(1, request()).job_id
        assert service.process_job(1, job_id).status == "ready"


@pytest.mark.parametrize("kind, expected_attempts", [("busy", 3), ("missing_table", 1)])
def test_database_retries_are_bounded_and_only_for_contention(voice_db, kind, expected_attempts):
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError

    with voice_db() as setup:
        bind = setup.get_bind()
    worker = create_engine(bind.url, connect_args={"timeout": 0.02})
    attempts = []
    with bind.connect() as writer, Session(worker) as db:
        writer.exec_driver_sql("BEGIN IMMEDIATE")

        def write():
            assert not db.in_transaction()
            attempts.append(len(attempts))
            if kind == "busy":
                db.execute(text("UPDATE voice_reading_jobs SET status='queued' WHERE job_id=-1"))
            else:
                db.execute(text("SELECT * FROM absent_test_table"))

        with pytest.raises(OperationalError):
            StoryVoiceReadingRepository(db).retry_locked_write(write, lambda: None)
        assert len(attempts) == expected_attempts
        assert not db.in_transaction()
    worker.dispose()


def test_replaced_worker_cannot_attach_audio_after_a_busy_retry(voice_db):
    with voice_db() as db:
        bind = db.get_bind()
    worker = create_engine(bind.url, connect_args={"timeout": 0.03})
    conflicts = []

    with bind.connect() as writer, Session(worker, expire_on_commit=False) as db:

        @event.listens_for(worker, "handle_error")
        def replace_lease(ctx):
            conflicts.append(ctx.original_exception.sqlite_errorcode)
            writer.exec_driver_sql(
                "UPDATE voice_reading_jobs SET updated_at='2030-01-01 00:00:00.000000' "
                "WHERE job_id=?",
                (job_id,),
            )
            writer.commit()

        class Replaced(SceneProvider):
            fail_scene = False

            def synthesize_scene(self, context, voice_id, speed, on_progress=None):
                audio = super().synthesize_scene(context, voice_id, speed, on_progress)
                if len(self.calls) == 2:
                    writer.exec_driver_sql("BEGIN IMMEDIATE")
                return audio

        provider = Replaced()
        service = reading.StoryVoiceReadingService(
            StoryVoiceReadingRepository(db), provider=provider
        )
        job_id = service.request_reading(1, request()).job_id
        result = service.process_job(1, job_id)
        assert conflicts == [sqlite3.SQLITE_BUSY]
        assert result.status == "processing"
        assert len(provider.calls) == 2
    worker.dispose()
    with voice_db() as reader:
        job = reader.get(VoiceReadingJob, job_id)
        assert job.updated_at.year == 2030
        assert job.segments[0].status == "ready"
        assert job.segments[1].asset_id is None
        assert reader.query(GeneratedVoiceAsset).count() == 1

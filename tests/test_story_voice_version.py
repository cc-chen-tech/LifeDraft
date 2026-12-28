"""Real local audio and SQLite contracts for a visible story and its paragraph clock."""

from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.api.deps import create_token
from src.api.main import app
from src.database.models import Base, Game, GeneratedVoiceAsset, SessionLocal, VOICE_ASSET_VERSION
from src.services.minimax_config import MiniMaxConfig
from src.services.minimax_story_tts_provider import MiniMaxTTSProvider
from src.services.story_tts_provider import DeterministicTTSProvider
from src.services.story_voice_reading import StoryVoiceReadingService, normalize_text_hash
from src.services.story_voice_repository import StoryVoiceReadingRepository
from tests.test_story_voice_chapter_contract import _request, _user

pytestmark = [pytest.mark.integration]

OLD = "城门开了。\n\n守卫递来一封写给他的信。 他收下信。"
REVISED = "城门开了。 守卫递来一封写给他的信。\n\n他收下信。"


@pytest.fixture
def audio_db(tmp_path: Path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'voice-version.sqlite'}")
    Base.metadata.create_all(engine)
    monkeypatch.setitem(SessionLocal.kw, "bind", engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        with sessions.begin() as session:
            user_id = _user(session)
            session.add(Game(game_id=901, user_id=user_id, initial_state={}))
        yield sessions, user_id
    finally:
        engine.dispose()


def reader(session):
    return StoryVoiceReadingService(
        StoryVoiceReadingRepository(session), provider=DeterministicTTSProvider()
    )


@pytest.mark.parametrize("revised", [REVISED, OLD.replace("\n\n", " ")])
def test_regrouped_prose_cannot_borrow_another_editions_audio_or_seek_cues(audio_db, revised):
    sessions, user = audio_db
    with sessions() as db:
        service = reader(db)
        first = service.request_reading(user, _request(OLD))
        db.commit()
        prior = service.process_job(user, first.job_id)
        assert prior.status == "ready"
    with sessions() as db:
        service = reader(db)
        revised_job = service.request_reading(user, _request(revised))
        assert revised_job.job_id != first.job_id
        db.commit()
        current = service.process_job(user, revised_job.job_id)
        assert current.status == "ready" and current.audio_url != prior.audio_url
        assert len(current.segments) == len(revised.split("\n\n"))
        assert current.segments[0].end_ms != prior.segments[0].end_ms
        assert db.query(GeneratedVoiceAsset).filter_by(status="ready").count() == 2
        history = service.request_reading(user, _request(OLD, source_type="history_round"))
        assert history.job_id == first.job_id and history.audio_url == prior.audio_url


def test_late_completion_keeps_the_new_request_and_unchanged_history_reusable(audio_db):
    sessions, user = audio_db
    with sessions() as db:
        service = reader(db)
        old = service.request_reading(user, _request(OLD))
        newer = service.request_reading(user, _request(REVISED))
        db.commit()
        new_audio = service.process_job(user, newer.job_id)
        old_audio = service.process_job(user, old.job_id)
        assert new_audio.audio_url != old_audio.audio_url
    with sessions() as db:
        service = reader(db)
        for text, expected in [(OLD, old_audio), (REVISED, new_audio)]:
            reloaded = service.request_reading(user, _request(text.replace("\n", "\r\n")))
            assert reloaded.job_id == expected.job_id and reloaded.audio_url == expected.audio_url
        assert normalize_text_hash(OLD) == normalize_text_hash(REVISED)


FIRST_LAYOUT = "p1-516c6b9fc7a2619e8ad71a9079a53f2e0e2b11e1e29f8e652ed25e99290c375e"
REVISED_LAYOUT = "p1-2dca0bc3cc1d92dde82daf5928aacb247958e6d65a32153b3f2ab37cb886a12f"


def _legacy_job(db, user, text, *, provider=None, speed=1.25):
    request = _request(text)
    request.speed = speed
    metadata = (provider or DeterministicTTSProvider()).metadata()
    key = normalize_text_hash(
        ":".join(
            [
                str(user),
                request.context.text_hash,
                request.voice_id,
                str(request.speed),
                metadata.provider,
                metadata.model,
                f"asset-v{VOICE_ASSET_VERSION}",
            ]
        )
    )
    return StoryVoiceReadingRepository(db).create_chapter_job(
        user_id=user,
        context=request.context.model_dump(),
        voice_id=request.voice_id,
        speed=request.speed,
        dedupe_key=key,
        paragraphs=text.split("\n\n"),
    )


def test_prior_client_job_remains_reusable_only_for_its_own_spoken_paragraphs(audio_db):
    sessions, user = audio_db
    with sessions.begin() as db:
        original = _legacy_job(db, user, OLD)
        db.flush()
        original_id = original.job_id
    with sessions() as db:
        service = reader(db)
        assert service.request_reading(user, _request(OLD)).job_id == original_id
        assert service.request_reading(user, _request(REVISED)).job_id != original_id


@pytest.mark.parametrize("cast", ["", "-cast-3"])
@pytest.mark.parametrize("speed, restored_ms", [(1.0, 1819), (1.25, 0)])
async def test_resume_legacy_progress_only_when_the_saved_audio_confirms_the_layout(
    audio_db, cast, speed, restored_ms
):
    sessions, user = audio_db
    flat_hash = normalize_text_hash(OLD) + cast
    with sessions.begin() as db:
        _legacy_job(db, user, OLD, speed=speed)
        db.flush()
        StoryVoiceReadingRepository(db).upsert_progress(
            user_id=user,
            game_id=901,
            day_index=9,
            story_date="2026-08-15",
            text_hash=flat_hash,
            voice_id="warm_female",
            speed=speed,
            paragraph_index=1,
            position_ms=1819,
            completed=False,
        )
    query = {
        "game_id": 901,
        "day_index": 9,
        "speed": speed,
        "voice_id": "warm_female",
        "legacy_text_hash": flat_hash,
        "text_hash": FIRST_LAYOUT + cast,
    }
    url = "/api/voice-reading/progress"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": f"Bearer {create_token(user)}"},
    ) as api:
        old = await api.get(url, params=query)
        assert old.status_code == 200 and old.json()["position_ms"] == restored_ms
        assert old.json()["paragraph_index"] == 1 and old.json()["text_hash"] == FIRST_LAYOUT + cast
        for changes in [
            {"text_hash": REVISED_LAYOUT + cast},
            {"text_hash": FIRST_LAYOUT + "-cast-4"},
            {"speed": 1.5},
            {"voice_id": "calm_male"},
            {"day_index": 10},
            {"game_id": 902},
        ]:
            assert (await api.get(url, params={**query, **changes})).status_code == 404
        with sessions.begin() as db:
            # A later worker cannot make yesterday's flat checkpoint fit a new layout.
            request = _request(REVISED)
            request.speed = speed
            reader(db).request_reading(user, request)
        assert (await api.get(url, params=query)).json()["position_ms"] == restored_ms
        assert (
            await api.get(url, params={**query, "text_hash": REVISED_LAYOUT + cast})
        ).status_code == 404
        saved = await api.patch(url, json={**old.json(), "position_ms": 2140})
        assert saved.status_code == 200
        assert (await api.get(url, params=query)).json()["position_ms"] == 2140
        assert (await api.get(url, params={**query, "text_hash": flat_hash})).json()[
            "position_ms"
        ] == 1819

        # A legacy client then writes a checkpoint which could refer to either
        # chapter. Only the new, explicitly keyed position is safe to restore.
        assert (
            await api.patch(url, json={**old.json(), "text_hash": flat_hash, "position_ms": 2820})
        ).status_code == 200
        assert (
            await api.get(url, params={**query, "text_hash": REVISED_LAYOUT + cast})
        ).status_code == 404
        assert (await api.get(url, params=query)).json()["position_ms"] == 2140


@pytest.fixture
def local_audio(tmp_path):
    return MiniMaxTTSProvider(
        config=MiniMaxConfig.from_env(
            env={"MINIMAX_E2E_LOCAL_AUDIO": "true"}, voice_asset_dir=tmp_path / "audio"
        )
    )


def test_merging_a_pre_upgrade_chapter_cannot_reuse_the_legacy_sound_file(audio_db, local_audio):
    provider = local_audio
    sessions, user = audio_db
    request = _request(OLD)
    context = {**request.context.model_dump(), "paragraphs": OLD.split("\n\n")}
    original = provider.synthesize(context, request.voice_id, request.speed)
    assert original.storage_path is not None
    with sessions.begin() as db:
        asset = StoryVoiceReadingRepository(db).create_asset(
            user_id=user,
            context=context,
            voice_id=request.voice_id,
            speed=request.speed,
            provider=original.provider,
            model=original.model,
            storage_path=original.storage_path,
            duration_ms=original.duration_ms,
            status="ready",
        )
        original_id = asset.asset_id
    with sessions() as db:
        reader = StoryVoiceReadingService(StoryVoiceReadingRepository(db), provider=provider)
        single = reader.request_reading(user, _request(OLD.replace("\n\n", " ")))
        db.commit()
        ready = reader.process_job(user, single.job_id)
        assert ready.status == "ready" and len(ready.segments) == 1
        assert ready.audio_url != original.storage_path
        assert db.get(GeneratedVoiceAsset, original_id).status == "ready"


@pytest.mark.parametrize(
    "selected, expected",
    [(0.5, [0.5, 0.5]), (0.75, [0.75, 0.72]), (1.25, [1.25, 1.2]), (1.5, [1.5, 1.44])],
)
def test_each_solo_scene_honors_the_listeners_speed_before_assembly(
    audio_db, local_audio, selected, expected
):
    sessions, user = audio_db
    with sessions() as db:
        service = StoryVoiceReadingService(StoryVoiceReadingRepository(db), provider=local_audio)
        request = _request("城门开了。\n\n黑暗笼罩了城门。")
        request.speed = selected
        job = service.request_reading(user, request)
        db.commit()
        ready = service.process_job(user, job.job_id)
        assert ready.status == "ready"
        scenes = (
            db.query(GeneratedVoiceAsset)
            .filter(GeneratedVoiceAsset.asset_id != ready.asset_id)
            .order_by(GeneratedVoiceAsset.asset_id)
            .all()
        )
        assert [scene.speed for scene in scenes] == pytest.approx(expected)
        assert [scene.context_json["speed"] for scene in scenes] == pytest.approx(expected)
        assert service.request_reading(user, request).job_id == ready.job_id


def test_revised_solo_tempo_cannot_reuse_a_previous_job_or_chapter_file(audio_db, local_audio):
    sessions, user = audio_db
    with sessions() as db:
        service = StoryVoiceReadingService(StoryVoiceReadingRepository(db), provider=local_audio)
        request = _request(OLD)
        request.speed = 1.5
        original = service.request_reading(user, request)
        db.commit()
        prior = service.process_job(user, original.job_id)
        request.context.narration_plan = {
            "segments": [
                {
                    "paragraph_index": i,
                    "speed": tempo,
                    "emotion": "calm",
                    "pause_after_ms": 0,
                    "vocal_cue": "",
                }
                for i, tempo in enumerate([0.9, 1.5])
            ]
        }
        changed = service.request_reading(user, request)
        assert changed.job_id != original.job_id
        db.commit()
        newer = service.process_job(user, changed.job_id)
        assert newer.status == prior.status == "ready" and newer.audio_url != prior.audio_url
        assert service.request_reading(user, request).job_id == newer.job_id
        assert db.get(GeneratedVoiceAsset, prior.asset_id).status == "ready"
        assert [
            asset.speed
            for asset in db.query(GeneratedVoiceAsset)
            .filter(
                GeneratedVoiceAsset.asset_id > prior.asset_id,
                GeneratedVoiceAsset.asset_id != newer.asset_id,
            )
            .order_by(GeneratedVoiceAsset.asset_id)
            .all()
        ] == pytest.approx([1.35, 2.0])


@pytest.mark.parametrize("selected, reusable", [(1.0, True), (1.5, False)])
def test_old_solo_jobs_only_remain_reusable_at_their_actual_tempo(
    audio_db, local_audio, selected, reusable
):
    sessions, user = audio_db
    with sessions.begin() as db:
        job = _legacy_job(db, user, OLD, provider=local_audio, speed=selected)
        original_id = job.job_id
    with sessions() as db:
        service = StoryVoiceReadingService(StoryVoiceReadingRepository(db), provider=local_audio)
        request = _request(OLD)
        request.speed = selected
        selected_job = service.request_reading(user, request)
        assert (selected_job.job_id == original_id) is reusable
        assert service.request_reading(user, request).job_id == selected_job.job_id


def test_old_custom_solo_tempo_is_not_the_default_one_x_recording(audio_db, local_audio):
    sessions, user = audio_db
    text = "门外传来敲门声。"
    with sessions.begin() as db:
        original = _legacy_job(db, user, text, provider=local_audio, speed=1.0)
        original_id = original.job_id
        original.context_json = {
            **original.context_json,
            "narration_plan": {
                "source": "request",
                "segments": [
                    {
                        "paragraph_index": 0,
                        "speed": 0.75,
                        "emotion": "calm",
                        "vocal_cue": "",
                        "pause_after_ms": 0,
                    }
                ],
            },
        }
        context = {**original.context_json, "paragraphs": [text]}
        old = local_audio.synthesize(context, original.voice_id, 1.0)
        context["paragraph_cues"] = [
            {"paragraph_index": 0, "start_ms": 0, "end_ms": old.duration_ms}
        ]
        asset = StoryVoiceReadingRepository(db).create_asset(
            user_id=user,
            context=context,
            voice_id=original.voice_id,
            speed=1.0,
            provider=old.provider,
            model=old.model,
            storage_path=old.storage_path,
            duration_ms=old.duration_ms,
            status="ready",
        )
        old_asset_id = asset.asset_id
    with sessions() as db:
        service = StoryVoiceReadingService(StoryVoiceReadingRepository(db), provider=local_audio)
        request = _request(text)
        request.speed = 1.0
        job = service.request_reading(user, request)
        assert job.job_id != original_id
        db.commit()
        ready = service.process_job(user, job.job_id)
        assert ready.status == "ready" and ready.audio_url != old.storage_path
        assert db.get(GeneratedVoiceAsset, old_asset_id).status == "ready"


@pytest.mark.parametrize(
    "speed, custom, rendered, expected",
    [
        (1.5, False, False, 0), (0.75, False, False, 0), (1.0, False, False, 1819),
        (1.0, True, False, 0), (1.5, False, True, 1819),
    ],
)
async def test_old_solo_resume_never_skips_unheard_words(
    audio_db, local_audio, speed, custom, rendered, expected
):
    sessions, user = audio_db
    with sessions() as db:
        job = _legacy_job(db, user, OLD, provider=local_audio, speed=speed)
        if custom:
            job.context_json = {
                **job.context_json,
                "narration_plan": {"source": "request", "segments": [
                    {"paragraph_index": i, "speed": 0.75, "emotion": "calm",
                     "vocal_cue": "", "pause_after_ms": 0} for i in range(2)
                ]},
            }
        db.commit()
        if rendered:
            service = StoryVoiceReadingService(StoryVoiceReadingRepository(db), provider=local_audio)
            assert service.process_job(user, job.job_id).status == "ready"
        StoryVoiceReadingRepository(db).upsert_progress(
            user_id=user, game_id=901, day_index=9, story_date="2026-08-15",
            text_hash=normalize_text_hash(OLD), voice_id="warm_female", speed=speed,
            paragraph_index=1, position_ms=1819, completed=False,
        )
        db.commit()
    query = {
        "game_id": 901, "day_index": 9, "speed": speed, "voice_id": "warm_female",
        "legacy_text_hash": normalize_text_hash(OLD), "text_hash": FIRST_LAYOUT,
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {create_token(user)}"},
    ) as client:
        url = "/api/voice-reading/progress"
        result = await client.get(url, params=query)
        assert result.status_code == 200
        restored = result.json()
        assert restored["paragraph_index"] == 1 and restored["position_ms"] == expected
        flat = await client.get(url, params={**query, "text_hash": normalize_text_hash(OLD)})
        assert flat.json()["position_ms"] == 1819
        saved = await client.patch(url, json={**restored, "position_ms": 1234})
        assert saved.status_code == 200
        assert (await client.get(url, params=query)).json()["position_ms"] == 1234


def test_custom_pause_changes_the_file_even_at_equal_effective_speed(audio_db, local_audio):
    sessions, user = audio_db
    paths = []
    with sessions() as db:
        service = StoryVoiceReadingService(StoryVoiceReadingRepository(db), provider=local_audio)
        for selected, tempo, pause in [(1.0, 0.75, 0), (1.5, 0.5, 900)]:
            request = _request(OLD)
            request.speed = selected
            request.context.narration_plan = {"segments": [
                {"paragraph_index": i, "speed": tempo, "emotion": "calm",
                 "vocal_cue": "", "pause_after_ms": pause if i == 0 else 0} for i in range(2)
            ]}
            job = service.request_reading(user, request)
            db.commit()
            assert service.process_job(user, job.job_id).status == "ready"
            scenes = db.query(GeneratedVoiceAsset).filter(
                GeneratedVoiceAsset.asset_id != service.get_job(user, job.job_id).asset_id
            ).order_by(GeneratedVoiceAsset.asset_id.desc()).limit(2).all()
            first, last = reversed(scenes)
            assert first.speed == last.speed == 0.75
            assert first.context_json["pause_after_ms"] == pause
            paths.append([first.storage_path, last.storage_path])
    assert paths[0][0] != paths[1][0]
    assert paths[0][1] == paths[1][1]


def test_identical_first_and_last_paragraphs_have_different_default_pauses(audio_db, local_audio):
    sessions, user = audio_db
    with sessions() as db:
        service = StoryVoiceReadingService(StoryVoiceReadingRepository(db), provider=local_audio)
        request = _request("城门开了。\n\n城门开了。")
        job = service.request_reading(user, request)
        db.commit()
        assert service.process_job(user, job.job_id).status == "ready"
        first, last = db.query(GeneratedVoiceAsset).filter(
            GeneratedVoiceAsset.asset_id != service.get_job(user, job.job_id).asset_id
        ).order_by(GeneratedVoiceAsset.asset_id).all()
        assert first.context_json["pause_after_ms"] == 120
        assert last.context_json["pause_after_ms"] == 0
        assert first.storage_path != last.storage_path


def test_new_default_pause_cannot_reuse_an_old_assembly_with_longer_silence(audio_db, local_audio):
    sessions, user = audio_db
    request = _request(OLD)
    request.speed = 1.0
    # A file from an older render may survive without a corresponding DB asset.
    context = {**request.context.model_dump(), "text_hash": FIRST_LAYOUT, "paragraphs": OLD.split("\n\n")}
    original = local_audio.synthesize(context, request.voice_id, request.speed)
    assert original.storage_path is not None
    with sessions() as db:
        service = StoryVoiceReadingService(StoryVoiceReadingRepository(db), provider=local_audio)
        job = service.request_reading(user, request)
        db.commit()
        ready = service.process_job(user, job.job_id)
        assert ready.status == "ready"
        assert db.get(GeneratedVoiceAsset, ready.asset_id).storage_path != original.storage_path
        assert service.request_reading(user, request).job_id == job.job_id

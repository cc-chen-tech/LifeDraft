"""SQLite contracts for the two ways a speculative day can become playable."""

import hashlib
import json
from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine, event

from config.feature_flags import reset_features, set_feature
from scripts.model_smoke import _create_owned_fixture
from src.ai.harness.quality_level import QualityLevel
from src.ai.models import GameEvent
from src.api.deps import create_token
from src.api.session_store import session_store
from src.database.models import Base, DailyRecommendedPrefetch, SessionLocal
from src.database.singletons import get_game_db
from src.game.daily_timeline import build_daily_timeline
from src.game.game_loop import GameLoop
from src.game.round.daily_choice_processor import DailyChoiceProcessor
from src.game.state import PlayerState
from src.services.daily_recommended_prefetch import (
    _promote_demanded_prefetch,
    ensure_daily_recommended_prefetch,
    finalize_choice_prefetch,
    probe_demanded_prefetch,
    resolve_choice_prefetch_for_game,
)
from src.services.daily_recommended_prefetch_repository import DailyRecommendedPrefetchRepository
from tests.story_provider import provider

pytestmark = [pytest.mark.integration]

ORIGINAL = "于谦登上城楼。\n\n他伫立着久久没有说话。\n\n城外又传来一阵马蹄声。"
REVISED = ORIGINAL.replace("他伫立着久久没有说话。", "他展开一张旧舆图。")
OPTIONS = [
    {"text": "打开城门查看道路", "effects": {"mood": 1}, "likely_choice": True},
    {"text": "持剑下楼查看", "effects": {"energy": -1}},
    {"text": "叫来守卫询问情况", "effects": {"knowledge": 1}},
]
REVISED_OPTIONS = [
    {**o, "text": t}
    for o, t in zip(OPTIONS, ["留在城楼研读舆图", "向斥候询问山路", "派人查明马蹄声的来处"])
]


@pytest.fixture
def game(tmp_path, request):
    # A file-backed database lets the actual FastAPI worker thread see the same
    # committed rows and SQLite refusal triggers as the test thread.
    engine = create_engine(f"sqlite:///{tmp_path / 'daily-prefetch.sqlite'}")
    Base.metadata.create_all(engine)
    original_bind = SessionLocal.kw["bind"]
    SessionLocal.configure(bind=engine)
    set_feature("daily_recommended_prefetch", True)
    set_feature("daily_recommended_tts_prefetch", False)
    set_feature("daily_world_projection_v1", False)
    set_feature("soft_narrative_lengths", True)
    try:
        user_id, game_id = _create_owned_fixture(language="zh")
        state = PlayerState(
            player_name="于谦",
            age=25,
            timeline_version=2,
            character_settings={"name": "于谦", "era": {"year": 1421}, "age": {"age": 25}},
            timeline=build_daily_timeline(start_date="1421-04-10", day_index=1),
        )
        state.current_event_data = GameEvent(
            event_description=ORIGINAL, options=OPTIONS, event_id="source",
            revision=1, story_date="1421-04-11",
        ).model_dump()
        db = get_game_db()
        assert db.save_game_progress(game_id, state)
        responses = getattr(request, "param", (
            (REVISED, "stop"),
            (json.dumps({"options": REVISED_OPTIONS}, ensure_ascii=False), "stop"),
        ))
        with provider(*responses) as (generator, requests, _):
            loop = GameLoop(language="zh", ai_generator=generator, quality_level="expert")
            loop.load_game(db.load_saved_game(game_id, user_id))
            session_store.put(game_id, loop, user_id=user_id)
            try:
                yield loop, user_id, requests
            finally:
                session_store.remove(game_id, user_id)
                loop._daily_postprocessor.shutdown(wait=True)
                loop.shutdown()
    finally:
        reset_features()
        SessionLocal.configure(bind=original_bind)
        engine.dispose()


def _claim(loop, user_id):
    pending = []
    task_id = ensure_daily_recommended_prefetch(
        game_id=loop.game_id, game_loop=loop, user_id=user_id, submitter=pending.append,
    )
    assert task_id and len(pending) == 1
    with SessionLocal() as db:
        token = DailyRecommendedPrefetchRepository(db).claim(task_id)
        db.commit()
    assert token
    return task_id, token


def _next_event(prose="于谦带队出城，直奔路口。"):
    return GameEvent(
        event_id="next", revision=1, story_date="1421-04-12", event_description=prose,
        options=[{**option, "likely_choice": False} for option in OPTIONS],
    ).model_dump(mode="json")


def _ready(task_id, token, payload):
    with SessionLocal() as db:
        stored = DailyRecommendedPrefetchRepository(db).mark_story_ready(task_id, token, payload)
        db.commit()
    return stored


def _choose(loop, revision=1, option_index=0):
    resolution = resolve_choice_prefetch_for_game(
        game_loop=loop, game_id=loop.game_id, option_index=option_index,
    )
    processor = DailyChoiceProcessor(
        player_state_getter=lambda: loop.player_state,
        current_event_getter=lambda: loop.current_event,
        current_event_setter=lambda event: setattr(loop, "current_event", event),
        settlement_lock=loop._daily_mutation_lock,
    )
    result = processor.make_choice(
        event_id="source", revision=revision, option_index=option_index,
        persist_callback=lambda state: get_game_db().save_game_progress(loop.game_id, state),
        prefetched_event=resolution.next_event,
    )
    finalize_choice_prefetch(resolution)
    return result


@contextmanager
def _refuse_saves():
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql("""
            CREATE TRIGGER refuse_daily_save BEFORE INSERT ON game_states
            BEGIN SELECT RAISE(ABORT, 'controlled SQLite refusal'); END;
        """)
    try:
        yield
    finally:
        with SessionLocal.begin() as db:
            db.connection().exec_driver_sql("DROP TRIGGER refuse_daily_save")


@pytest.mark.parametrize("index", [0, 1])
def test_refused_save_leaves_existing_worker_undemanded_and_reusable(game, index):
    loop, user_id, requests = game
    task_id, token = _claim(loop, user_id)
    with _refuse_saves(), pytest.raises(RuntimeError, match="daily_choice_persistence_failed"):
        _choose(loop, option_index=index)
    with SessionLocal() as db:
        row = db.get(DailyRecommendedPrefetch, task_id)
        assert (row.status, row.demanded) == ("processing", False)
    assert _ready(task_id, token, _next_event())
    assert _choose(loop)["prefetch_hit"] is True
    assert len(get_game_db().load_saved_game(loop.game_id, user_id)["day_history"]) == 1
    assert requests == []


@pytest.mark.parametrize("route", ["rewrite", "rewrite-stream"])
def test_failed_rewrite_keeps_original_task_until_new_revision_commits(game, client, route):
    loop, user_id, requests = game
    task_id, token = _claim(loop, user_id)
    with _refuse_saves():
        response = client.post(
            f"/api/games/{loop.game_id}/{route}",
            headers={"Authorization": f"Bearer {create_token(user_id)}"},
            json={"full_story": ORIGINAL, "segment_to_replace": "他伫立着久久没有说话。",
                  "user_instruction": "看舆图。", "language": "zh"},
        )
    assert response.status_code == 500 or "event: error" in response.text
    assert len(requests) == 2 and loop.current_event.revision == 1
    assert _ready(task_id, token, _next_event())
    assert _choose(loop)["prefetch_hit"] is True


@contextmanager
def _hold_next_prefetch():
    """Keep the newly enqueued branch pending while the *old* worker finishes."""
    from threading import Barrier, Event

    from src.services.daily_recommended_prefetch import (
        _get_prefetch_executor,
        shutdown_daily_recommended_prefetch,
    )

    ready, release = Barrier(3, timeout=15), Event()

    def occupy_slot():
        ready.wait()
        assert release.wait(30)

    executor = _get_prefetch_executor()
    workers = [executor.submit(occupy_slot) for _ in range(2)]
    try:
        ready.wait()
        yield
    finally:
        # Cancel only the pending task created in this synthetic test. Neither
        # a real provider request nor a worker may outlive the isolated DB.
        shutdown_daily_recommended_prefetch(wait=False)
        release.set()
        for worker in workers:
            worker.result(timeout=5)


def test_late_worker_cannot_publish_after_refusal_rewrite_and_same_index_choice(game, client):
    loop, user_id, requests = game
    task_id, token = _claim(loop, user_id)
    with _refuse_saves(), pytest.raises(RuntimeError, match="daily_choice_persistence_failed"):
        _choose(loop)
    with _hold_next_prefetch():
        response = client.post(
            f"/api/games/{loop.game_id}/rewrite",
            headers={"Authorization": f"Bearer {create_token(user_id)}"},
            json={"full_story": ORIGINAL, "segment_to_replace": "他伫立着久久没有说话。",
                  "user_instruction": "看舆图。", "language": "zh"},
        )
        assert response.status_code == 200
        assert loop.current_event.revision == 2
        assert loop.current_event.options[0].text == "留在城楼研读舆图"
        assert not _choose(loop, revision=2)["prefetch_hit"]
        stored = _ready(task_id, token, _next_event())
        promoted = _promote_demanded_prefetch(task_id=task_id, game_id=loop.game_id, game_loop=loop)
        saved = get_game_db().load_saved_game(loop.game_id, user_id)
        assert saved["current_event_data"] is None and loop.current_event is None
        assert not stored and not promoted
        assert [r["revision"] for r in saved["day_history"]] == [2]
        assert len(requests) == 2


@pytest.mark.parametrize("late", [False, True, "worker"], ids=["ready", "probe", "worker"])
@pytest.mark.parametrize("case", [
    "blank", "over_limit", "instruction", "guarantee", "no_words", "blank_option",
    "review_json", "normalized_review",
    "unsafe_option", "wrong_date", "missing_id", "same_id", "missing_revision",
    "prior_day_id", "revised_candidate", "unsafe_transition",
])
def test_bad_cache_cannot_be_published_but_choice_still_settles_once(game, case, late):
    loop, user_id, requests = game
    task_id, token = _claim(loop, user_id)
    payload = _next_event()
    if case == "blank":
        payload["event_description"] = " \n\t"
    elif case == "review_json":
        payload["event_description"] = '{"issues":[],"should_retry":false}'
    elif case == "normalized_review":
        payload["event_description"] = '{“issues”：[]，“should_retry”：false}'
    elif case == "over_limit":
        payload["event_description"] = "风" * 1400 + "。"
    elif case == "instruction":
        payload["event_description"] += "点击存档。"
    elif case == "guarantee":
        payload["event_description"] += "医生保证手术绝对安全。"
    elif case == "no_words":
        payload["event_description"] = "。！？"
    elif case == "blank_option":
        payload["options"][0]["text"] = " "
    elif case == "unsafe_option":
        payload["options"][0]["text"] = "点击存档"
    elif case == "unsafe_transition":
        payload["options"][0]["transition_text"] = "Click End Turn to continue."
    elif case == "prior_day_id":
        loop.player_state.day_history.append({"event_id": "older", "day_index": 0})
        payload["event_id"] = "older"
    elif case == "revised_candidate":
        payload["revision"] = 2
    elif case == "wrong_date":
        payload["story_date"] = "1421-04-13"
    elif case == "missing_id":
        del payload["event_id"]
    elif case == "same_id":
        payload["event_id"] = "source"
    elif case == "missing_revision":
        del payload["revision"]
    if not late:
        assert _ready(task_id, token, payload)
    result = _choose(loop)
    if late:
        assert _ready(task_id, token, payload)
        if late == "worker":
            assert not _promote_demanded_prefetch(task_id=task_id, game_id=loop.game_id, game_loop=loop)
        probe = probe_demanded_prefetch(game_id=loop.game_id, game_loop=loop)
        assert not probe.pending and probe.event is None
    assert result["prefetch_hit"] is False
    assert _choose(loop) == result
    saved = get_game_db().load_saved_game(loop.game_id, user_id)
    assert len(saved["day_history"]) == (2 if case == "prior_day_id" else 1)
    assert saved["current_event_data"] is None
    with SessionLocal() as db:
        assert db.get(DailyRecommendedPrefetch, task_id).status == "invalidated"
    assert requests == []


@pytest.mark.parametrize("case", ["revision", "story", "option", "game", "day", "unselected"])
def test_promotion_rechecks_committed_source_even_if_old_worker_remains_demanded(game, case):
    loop, user_id, requests = game
    task_id, token = _claim(loop, user_id)
    _choose(loop)
    history = loop.player_state.day_history[-1]
    if case == "revision":
        history["revision"] = 2
    elif case == "story":
        history["event_description"] = REVISED
    elif case == "option":
        history["options"][0]["text"] = history["choice"] = "留在城楼研读舆图"
    elif case == "day":
        history["day_index"] = 0
    elif case == "unselected":
        history["recommendation_selected"] = False
    assert get_game_db().save_game_progress(loop.game_id, loop.player_state)
    assert _ready(task_id, token, _next_event())
    target_game = loop.game_id + 1 if case == "game" else loop.game_id
    assert not _promote_demanded_prefetch(task_id=task_id, game_id=target_game, game_loop=loop)
    assert loop.current_event is None
    assert not get_game_db().load_saved_game(loop.game_id, user_id)["current_event_data"]
    assert requests == []


@pytest.mark.parametrize("case", ["story", "option", "derived"])
def test_ready_hit_requires_same_story_and_options_but_allows_background_updates(game, case):
    loop, user_id, requests = game
    task_id, token = _claim(loop, user_id)
    if case == "story":
        loop.current_event.event_description = REVISED
    elif case == "option":
        loop.current_event.options[0].text = "留在城楼研读舆图"
    else:
        loop.player_state.established_facts.append({"fact": "守卫沿城楼巡逻。"})
    loop.player_state.current_event_data = loop.current_event.model_dump()
    assert _ready(task_id, token, _next_event())
    assert _choose(loop)["prefetch_hit"] is (case == "derived")
    saved = get_game_db().load_saved_game(loop.game_id, user_id)
    assert bool(saved["current_event_data"]) is (case == "derived")
    assert requests == []


@pytest.mark.parametrize("route", ["choice", "choice-sync"])
@pytest.mark.parametrize("index", [0, 1])
def test_replay_cannot_consume_or_cancel_the_following_days_prefetch(game, client, route, index):
    loop, user_id, requests = game
    task_id, token = _claim(loop, user_id)
    payload = _next_event()
    payload["options"][0]["likely_choice"] = True
    assert _ready(task_id, token, payload)
    first = _choose(loop)
    assert first["prefetch_hit"]
    next_id, _ = _claim(loop, user_id)
    response = client.post(
        f"/api/games/{loop.game_id}/{route}",
        headers={"Authorization": f"Bearer {create_token(user_id)}"},
        json={"event_id": "source", "revision": 1, "option_index": index},
    )
    if index == 0:
        if route == "choice":
            assert "event: complete" in response.text
        else:
            assert response.json() == first
    else:
        assert "event_already_settled" in response.text
    with SessionLocal() as db:
        row = db.get(DailyRecommendedPrefetch, next_id)
        assert (row.status, row.demanded) == ("processing", False)
    assert len(get_game_db().load_saved_game(loop.game_id, user_id)["day_history"]) == 1
    assert requests == []


@pytest.mark.parametrize(("language", "quality", "limit"), [
    ("zh", QualityLevel.FAST, 700), ("zh", "fast", 700), ("zh", "expert", 1400), ("zh", "master", 2200),
    ("en", "fast", 450), ("en", "expert", 900), ("en", "master", 1400),
])
@pytest.mark.parametrize("extra", [0, 1])
def test_cached_length_uses_current_tier_and_localized_units(game, language, quality, limit, extra):
    loop, user_id, requests = game
    loop.language = language
    loop.quality_level = quality
    task_id, token = _claim(loop, user_id)
    prose = ("风" * (limit + extra - 1) + "。" if language == "zh"
             else "wind " * (limit + extra - 1) + "fell.")
    assert _ready(task_id, token, _next_event(prose))
    assert _choose(loop)["prefetch_hit"] is (extra == 0)
    assert requests == []


def test_promote_retries_failed_save_without_installing_uncommitted_prose(game):
    loop, user_id, requests = game
    task_id, token = _claim(loop, user_id)
    assert not _choose(loop)["prefetch_hit"]
    assert _ready(task_id, token, _next_event("他重新检查堤防系统，并将文书存档。"))
    with _refuse_saves():
        assert not _promote_demanded_prefetch(task_id=task_id, game_id=loop.game_id, game_loop=loop)
    assert loop.current_event is None and loop.player_state.current_event_data is None
    assert get_game_db().load_saved_game(loop.game_id, user_id)["current_event_data"] is None
    probe = probe_demanded_prefetch(game_id=loop.game_id, game_loop=loop)
    assert probe.event == loop.current_event
    assert probe.event.event_id == "next"
    saved = get_game_db().load_saved_game(loop.game_id, user_id)
    assert saved["current_event_data"] == probe.event.model_dump()
    assert len(saved["day_history"]) == 1
    assert requests == []


@pytest.mark.parametrize("route", ["choice", "choice-sync"])
def test_replay_is_checked_against_the_original_options_even_if_next_day_has_fewer(game, client, route):
    loop, user_id, requests = game
    first = _choose(loop, option_index=2)
    new_event = _next_event()
    new_event["options"] = new_event["options"][:2]
    loop.current_event = GameEvent.model_validate(new_event)
    loop.player_state.current_event_data = new_event
    assert get_game_db().save_game_progress(loop.game_id, loop.player_state)
    response = client.post(
        f"/api/games/{loop.game_id}/{route}",
        headers={"Authorization": f"Bearer {create_token(user_id)}"},
        json={"event_id": "source", "revision": 1, "option_index": 2},
    )
    assert response.status_code == 200
    if route == "choice":
        assert "event: complete" in response.text
    else:
        assert response.json() == first
    assert requests == []


def test_reconnected_choice_keeps_the_event_id_separate_from_the_sse_cursor(game, client):
    loop, user_id, requests = game
    _choose(loop)
    session = session_store.get(loop.game_id, user_id)
    session.cache_sse_chunk("第一帧")
    session.cache_sse_chunk("第二帧")
    response = client.post(
        f"/api/games/{loop.game_id}/choice",
        headers={"Authorization": f"Bearer {create_token(user_id)}", "Last-Event-ID": "0"},
        json={"event_id": "source", "revision": 1, "option_index": 0},
    )
    assert "event: complete" in response.text
    assert "event: story" not in response.text
    assert len(loop.player_state.day_history) == 1
    assert requests == []


@pytest.mark.parametrize("replacement", ["event", "branch"])
def test_detached_loop_cannot_overwrite_a_newer_save(game, replacement):
    loop, user_id, requests = game
    task_id, token = _claim(loop, user_id)
    _choose(loop)
    newer = loop.player_state.model_copy(deep=True)
    if replacement == "event":
        newer.current_event_data = {**_next_event(), "event_id": "newly-generated"}
    else:
        newer.day_history[-1].update(revision=2, event_description=REVISED)
    assert get_game_db().save_game_progress(loop.game_id, newer)
    assert _ready(task_id, token, _next_event())
    assert not _promote_demanded_prefetch(task_id=task_id, game_id=loop.game_id, game_loop=loop)
    saved = get_game_db().load_saved_game(loop.game_id, user_id)
    assert saved["current_event_data"] == newer.current_event_data
    assert saved["day_history"][-1]["revision"] == newer.day_history[-1]["revision"]
    assert requests == []


def test_alternate_choice_cancels_original_worker_only_once_the_choice_commits(game):
    loop, user_id, requests = game
    task_id, token = _claim(loop, user_id)
    assert not _choose(loop, option_index=1)["prefetch_hit"]
    assert not _ready(task_id, token, _next_event())
    with SessionLocal() as db:
        row = db.get(DailyRecommendedPrefetch, task_id)
        assert row.status == "invalidated" and not row.demanded
    assert requests == []


@pytest.mark.parametrize("changed", [False, True])
def test_pre_upgrade_ready_row_needs_an_exact_legacy_state_digest(game, changed):
    loop, user_id, requests = game
    task_id, token = _claim(loop, user_id)
    event = loop.current_event
    state = loop.player_state.model_dump(mode="json", exclude={"resume_view", "scene_versions"})
    body = json.dumps(
        {"event": event.model_dump(mode="json"), "state": state},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    with SessionLocal.begin() as db:
        db.get(DailyRecommendedPrefetch, task_id).state_fingerprint = hashlib.sha256(body.encode()).hexdigest()
    assert _ready(task_id, token, _next_event())
    if changed:
        event.options[0].text = "留在城楼研读舆图"
        loop.player_state.current_event_data = event.model_dump()
    assert _choose(loop)["prefetch_hit"] is not changed
    assert requests == []


def test_new_body_cannot_reuse_a_worker_for_the_same_index_and_raw_event_version(game):
    loop, user_id, requests = game
    old_id, old_token = _claim(loop, user_id)
    loop.current_event.event_description = REVISED
    loop.player_state.current_event_data = loop.current_event.model_dump()
    assert get_game_db().save_game_progress(loop.game_id, loop.player_state)
    new_id, token = _claim(loop, user_id)
    assert new_id != old_id
    assert not _ready(old_id, old_token, _next_event())
    assert _ready(new_id, token, _next_event("于谦合上舆图。"))
    assert _choose(loop)["prefetch_hit"]
    assert loop.current_event.event_description == "于谦合上舆图。"
    assert requests == []


def test_pending_job_can_finish_during_settlement_and_be_promoted_exactly_once(game):
    loop, user_id, requests = game
    task_id, token = _claim(loop, user_id)
    resolution = resolve_choice_prefetch_for_game(
        game_loop=loop, game_id=loop.game_id, option_index=0,
    )
    assert resolution.next_event is None
    assert _ready(task_id, token, _next_event())
    processor = DailyChoiceProcessor(
        player_state_getter=lambda: loop.player_state,
        current_event_getter=lambda: loop.current_event,
        current_event_setter=lambda event: setattr(loop, "current_event", event),
    )
    result = processor.make_choice(
        event_id="source", revision=1, option_index=0,
        persist_callback=lambda state: get_game_db().save_game_progress(loop.game_id, state),
    )
    assert not result["prefetch_hit"]
    assert not _promote_demanded_prefetch(task_id=task_id, game_id=loop.game_id, game_loop=loop)
    finalize_choice_prefetch(resolution)
    probe = probe_demanded_prefetch(game_id=loop.game_id, game_loop=loop)
    assert probe.event.event_id == "next"
    assert not _promote_demanded_prefetch(task_id=task_id, game_id=loop.game_id, game_loop=loop)
    assert len(get_game_db().load_saved_game(loop.game_id, user_id)["day_history"]) == 1
    assert requests == []


# Narrative summary, world updates and entity extraction run concurrently.
# Each gets a valid response regardless of arrival order.
ENRICHMENT = ('{"summary":"于谦登上城楼。","fact_updates":[],"items":[],"characters":[],"landmarks":[]}', "stop")


@pytest.mark.parametrize("game", [(ENRICHMENT,) * 3], indirect=True, ids=["http"])
@pytest.mark.parametrize("route", ["choice", "choice-sync"])
@pytest.mark.parametrize("late", [False, True])
def test_http_choice_and_replay_do_not_regenerate_the_story(game, client, route, late):
    from src.services.entity_recognition_service import clear_entity_recognition_cache

    clear_entity_recognition_cache()
    loop, user_id, requests = game
    task_id, token = _claim(loop, user_id)
    if not late:
        assert _ready(task_id, token, _next_event())
    headers = {"Authorization": f"Bearer {create_token(user_id)}"}
    path = f"/api/games/{loop.game_id}/{route}"
    body = {"event_id": "source", "revision": 1, "option_index": 0}
    response = client.post(path, headers=headers, json=body)
    assert response.status_code == 200
    loop._daily_postprocessor.shutdown(wait=True)
    if late:
        assert _ready(task_id, token, _next_event())
    story = client.post(f"/api/games/{loop.game_id}/event-sync", headers=headers)
    assert story.json() == _next_event()
    replay = client.post(path, headers=headers, json=body)
    assert replay.text == response.text
    if route == "choice":
        assert "event: complete" in replay.text
    else:
        assert replay.json()["prefetch_hit"] is not late
    saved = get_game_db().load_saved_game(loop.game_id, user_id)
    assert len(saved["day_history"]) == 1
    assert saved["day_history"][0]["postprocessing_status"] == "complete"
    assert saved["current_event_data"] == _next_event()
    with SessionLocal() as db:
        assert db.get(DailyRecommendedPrefetch, task_id).status == "consumed"
    assert len(requests) == 3


@pytest.mark.parametrize("case", ["wrong_game", "wrong_date", "blank_id"])
def test_enqueue_requires_current_game_and_valid_source_day(game, case):
    loop, user_id, requests = game
    game_id = loop.game_id
    if case == "wrong_game":
        game_id += 1
    elif case == "wrong_date":
        loop.current_event.story_date = "1421-04-10"
    else:
        loop.current_event.event_id = ""
    pending = []
    assert ensure_daily_recommended_prefetch(
        game_id=game_id, game_loop=loop, user_id=user_id, submitter=pending.append,
    ) is None
    assert pending == [] and requests == []


@pytest.mark.parametrize("projection_enabled", [False, True])
def test_second_loop_can_win_between_prefetch_read_and_write(game, projection_enabled):
    loop, user_id, requests = game
    task_id, token = _claim(loop, user_id)
    _choose(loop)
    assert _ready(task_id, token, _next_event())
    set_feature("daily_world_projection_v1", projection_enabled)
    engine = SessionLocal.kw["bind"]
    game_db = get_game_db()
    newer = GameLoop(language="zh", ai_generator=loop.ai_generator)
    newer.game_id = loop.game_id
    newer.player_state = PlayerState.from_dict(game_db.load_saved_game(loop.game_id, user_id))
    replacement = {**_next_event(), "event_id": "freshly-generated"}
    newer.current_event = GameEvent.model_validate(replacement)
    newer.player_state.current_event_data = replacement
    saves = []

    # Commit on another connection at the first actual write in the worker's
    # save transaction, after it has read the previously settled branch.
    def interleave(conn, cursor, statement, parameters, context, executemany):
        if saves or not statement.startswith(("UPDATE games ", "INSERT INTO game_states ")):
            return
        saves.append(False)
        with newer._daily_mutation_lock:
            saves[0] = game_db.save_game_progress(loop.game_id, newer.player_state)

    event.listen(engine, "before_cursor_execute", interleave)
    try:
        promoted = _promote_demanded_prefetch(task_id=task_id, game_id=loop.game_id, game_loop=loop)
    finally:
        event.remove(engine, "before_cursor_execute", interleave)
        newer._daily_postprocessor.shutdown(wait=True)
        newer.shutdown()
    assert saves == [True]
    assert not promoted and loop.current_event is None
    assert game_db.load_saved_game(loop.game_id, user_id)["current_event_data"] == replacement
    with SessionLocal() as db:
        row = db.get(DailyRecommendedPrefetch, task_id)
        assert row.status == "story_ready" and row.demanded
    assert requests == []


def _settle(loop, index=0):
    from src.api.routers.gameplay.sse_helpers import _settle_daily_choice

    return _settle_daily_choice(loop, loop.game_id, event_id="source", revision=1, option_index=index)


def test_late_promotion_preserves_durable_enrichment_on_same_branch(game):
    loop, user_id, requests = game
    task_id, token = _claim(loop, user_id)
    _choose(loop)
    newer = loop.player_state.model_copy(deep=True)
    newer.established_facts.append({"fact": "守卫沿城楼巡逻。"})
    newer.day_history[-1]["postprocessing_status"] = "complete"
    assert get_game_db().save_game_progress(loop.game_id, newer)
    assert _ready(task_id, token, _next_event())
    assert _promote_demanded_prefetch(task_id=task_id, game_id=loop.game_id, game_loop=loop)
    saved = get_game_db().load_saved_game(loop.game_id, user_id)
    assert saved["current_event_data"]["event_id"] == "next"
    assert saved["established_facts"] == loop.player_state.established_facts == newer.established_facts
    assert saved["day_history"][-1]["postprocessing_status"] == "complete"
    assert not requests


@contextmanager
def _before_snapshot(change):
    engine = SessionLocal.kw["bind"]
    changes = []

    def interleave(conn, cursor, statement, parameters, context, executemany):
        if not changes and statement.startswith(("UPDATE games ", "INSERT INTO game_states ")):
            changes.append(None)
            changes[0] = change()

    event.listen(engine, "before_cursor_execute", interleave)
    try:
        yield
    finally:
        event.remove(engine, "before_cursor_execute", interleave)
    assert changes == [True]


@pytest.mark.parametrize("timing", ["before_read", "before_commit", "same_version"])
def test_detached_choice_refuses_a_newer_saved_source(game, timing):
    loop, user_id, requests = game
    task_id, token = _claim(loop, user_id)
    assert _ready(task_id, token, _next_event())
    newer = loop.player_state.model_copy(deep=True)
    newer.current_event_data.update(event_description=REVISED, revision=1 if timing == "same_version" else 2)
    db = get_game_db()

    def replace():
        return db.save_game_progress(loop.game_id, newer)

    if timing == "before_commit":
        with _before_snapshot(replace), pytest.raises(ValueError, match="stale_event"):
            _settle(loop)
    else:
        assert replace()
        with pytest.raises(ValueError, match="stale_event"):
            _settle(loop)
    saved = db.load_saved_game(loop.game_id, user_id)
    assert saved["current_event_data"] == newer.current_event_data
    assert saved["day_history"] == [] and loop.current_event.event_id == "source"
    assert not requests


@pytest.mark.parametrize("late", [True, False])
@pytest.mark.parametrize("change", ["invalidate", "payload"])
def test_changed_task_cannot_enter_the_choice_or_promotion_transaction(game, late, change):
    loop, user_id, requests = game
    task_id, token = _claim(loop, user_id)
    if late:
        _choose(loop)
    assert _ready(task_id, token, _next_event())

    def replace():
        with SessionLocal.begin() as db:
            if change == "invalidate":
                return DailyRecommendedPrefetchRepository(db).invalidate_task(task_id)
            db.get(DailyRecommendedPrefetch, task_id).next_event_json = _next_event("另一版正文。")
            return True

    with _before_snapshot(replace):
        if late:
            assert not _promote_demanded_prefetch(task_id=task_id, game_id=loop.game_id, game_loop=loop)
        else:
            with pytest.raises(ValueError, match="stale_event"):
                _settle(loop)
    saved = get_game_db().load_saved_game(loop.game_id, user_id)
    assert len(saved["day_history"]) == int(late)
    assert saved["current_event_data"] == loop.player_state.current_event_data
    assert saved["current_event_data"] is None if late else loop.current_event.event_id == "source"
    assert not requests


def test_claimed_worker_skips_superseded_story_before_first_request(game):
    loop, user_id, requests = game
    callbacks = []
    task_id = ensure_daily_recommended_prefetch(
        game_id=loop.game_id, game_loop=loop, user_id=user_id, submitter=callbacks.append,
    )
    assert task_id and len(callbacks) == 1
    newer = loop.player_state.model_copy(deep=True)
    newer.current_event_data.update(event_description=REVISED, revision=2)
    assert get_game_db().save_game_progress(loop.game_id, newer)
    callbacks[0]()
    assert not requests
    with SessionLocal() as db:
        assert db.get(DailyRecommendedPrefetch, task_id).status == "invalidated"


def test_refused_save_cannot_log_sql_parameters(game, caplog):
    loop, _, requests = game
    loop.player_state.characters = {"guard": {"name": "SecretChapterCharacter"}}
    with _refuse_saves():
        assert not get_game_db().save_game_progress(loop.game_id, loop.player_state)
    assert "SecretChapterCharacter" not in caplog.text
    assert "parameters:" not in caplog.text
    assert not requests


@pytest.mark.parametrize("late", [False, True])
def test_cannot_publish_without_consuming_the_exact_task(game, late):
    loop, user_id, requests = game
    task_id, token = _claim(loop, user_id)
    if late:
        _choose(loop)
    assert _ready(task_id, token, _next_event())
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql(f"""
            CREATE TRIGGER refuse_consumption BEFORE UPDATE ON {DailyRecommendedPrefetch.__tablename__}
            WHEN NEW.status = 'consumed'
            BEGIN SELECT RAISE(ABORT, 'controlled SQLite refusal'); END;
        """)
    if late:
        assert not _promote_demanded_prefetch(task_id=task_id, game_id=loop.game_id, game_loop=loop)
    else:
        with pytest.raises(RuntimeError, match="daily_choice_persistence_failed"):
            _settle(loop)
    saved = get_game_db().load_saved_game(loop.game_id, user_id)
    assert saved["current_event_data"] == loop.player_state.current_event_data
    assert len(saved["day_history"]) == int(late)
    with SessionLocal() as db:
        row = db.get(DailyRecommendedPrefetch, task_id)
        assert row.status == "story_ready" and row.demanded is late
    assert not requests


def test_detached_duplicate_returns_durable_receipt_before_any_new_effect(game):
    loop, user_id, requests = game
    other = GameLoop(language="zh", ai_generator=loop.ai_generator)
    db = get_game_db()
    other.load_game(db.load_saved_game(loop.game_id, user_id))
    try:
        receipt = _choose(other)
        assert _settle(loop) == receipt
        with pytest.raises(ValueError, match="event_already_settled"):
            _settle(loop, index=1)
        saved = db.load_saved_game(loop.game_id, user_id)
        assert len(saved["day_history"]) == 1 and saved["mood"] == other.player_state.mood
        assert not requests
    finally:
        other._daily_postprocessor.shutdown(wait=True)
        other.shutdown()


def test_prefetch_double_database_failure_still_logs_terminal_identity(game, caplog):
    from src.services.daily_recommended_prefetch import _run_prefetch_worker

    loop, user_id, requests = game
    callbacks = []
    task_id = ensure_daily_recommended_prefetch(
        game_id=loop.game_id, game_loop=loop, user_id=user_id, submitter=callbacks.append,
    )
    assert task_id and callbacks
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql(f"""
            CREATE TRIGGER refuse_failure BEFORE UPDATE ON {DailyRecommendedPrefetch.__tablename__}
            WHEN NEW.status = 'failed'
            BEGIN SELECT RAISE(ABORT, 'private persistence detail'); END;
        """)
    # A bad choice cannot be projected, and the second write fails in SQLite.
    with caplog.at_level("INFO", logger="diagnostic"):
        _run_prefetch_worker(
            task_id=task_id, game_id=loop.game_id, user_id=user_id, source_loop=loop,
            snapshot_state=loop.player_state, snapshot_event=loop.current_event,
            option_index=len(loop.current_event.options), language="zh",
        )
    records = [r.event_data for r in caplog.records if hasattr(r, "event_data")]
    failures = {
        (r["event"], r["phase"]) for r in records if r.get("outcome") == "failed"
        and (r.get("job_id"), r.get("user_id"), r.get("game_id")) == (task_id, user_id, loop.game_id)
    }
    assert ("prefetch_operation", "generation") in failures
    assert ("prefetch_failure_persistence", "save_failure") in failures
    assert not requests and "private" not in str(records) and ORIGINAL not in str(records)
    with SessionLocal() as db:
        assert db.get(DailyRecommendedPrefetch, task_id).status == "processing"

"""A declined monthly draft must not be requested on every cold load."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event, current_thread

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from config.feature_flags import reset_features, set_feature
from scripts.model_smoke import _create_owned_fixture
from src.ai.budgets import measure_narrative_length
from src.api.services.daily_worker_save import bind_daily_worker, save_daily_enrichment
from src.api.session_store import session_store
from src.database.save_point_repository import SavePointRepository
from src.database.singletons import get_game_db
from src.game.daily_timeline import build_daily_timeline
from src.game.game_loop import GameLoop
from src.game.period_summaries import needs_period_repair
from src.game.state import PlayerState
from tests.story_snapshot_fixture import before_provider_reply, client as api_client, snapshots
from tests.story_snapshot_fixture import db_engine  # noqa: F401
from tests.test_narrative_envelopes import loopback

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("story_edit_db")]
FLAG = "four_week_retry_limit"
ACCEPTED = "小叶签好了租约，书店继续营业。"


@pytest.fixture(autouse=True)
def limit_reloads():
    set_feature(FLAG, True)
    try:
        yield
    finally:
        reset_features()


def _save(language="zh"):
    user, game = _create_owned_fixture(language=language)
    state = PlayerState(
        timeline=build_daily_timeline(start_date="2026-01-01", day_index=28),
        week=4, timeline_version=2,
        day_history=[
            dict(day_index=i, event_id=f"d{i}", story_date=f"2026-01-{i+1:02}", revision=1,
                 event_description="书店开门了。" if language == "zh" else "The shop opened.",
                 choice="查看租约" if language == "zh" else "Check the lease",
                 postprocessing_status="complete", status="committed")
            for i in range(28)
        ],
    )
    state.day_history[-1]["summary_milestones"] = ["long_term"]
    assert get_game_db().save_game_progress(game, state)
    return user, game


def _overflow(language="zh"):
    if language == "zh":
        end = "。窗外的雨停了。"
        text = ACCEPTED + ("她翻过收据，" * 60)[:321 - len(ACCEPTED + end)] + end
    else:
        text = "She signed. " + "She read the receipt, " * 54 + "then walked away."
    assert measure_narrative_length(text, language) == (321 if language == "zh" else 221)
    return text


def _resume(game, client, language="zh"):
    db = get_game_db()
    loop = GameLoop(language=language, ai_generator=client)
    loop.game_id = game
    bind_daily_worker(loop, game)
    try:
        loop.load_game(db.load_game_state(game))
        loop._daily_postprocessor.shutdown(wait=True)
        loop._period_postprocessor.shutdown(wait=True)
        return PlayerState.from_dict(db.load_game_state(game))
    finally:
        loop.shutdown()


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("enabled", [False, True])
def test_only_two_declined_drafts_for_the_same_month(language, enabled):
    set_feature(FLAG, enabled)
    _, game = _save(language)
    daily = get_game_db().load_game_state(game)["day_history"]
    with loopback(*[_overflow(language)] * 3) as (client, calls):
        counts = []
        for _ in range(3):
            saved = _resume(game, client, language)
            assert not saved.four_week_summaries and saved.day_history == daily
            assert needs_period_repair(saved, saved.day_history[-1])
            counts.append(len(calls))
        assert counts == [1, 2, 2 if enabled else 3]
        assert calls[0]["messages"] == calls[1]["messages"]


@pytest.mark.parametrize("change", ["story", "branch", "disabled"])
def test_changed_source_or_rollback_allows_recovery(change):
    user, game = _save()
    with loopback(_overflow(), _overflow(), ACCEPTED) as (client, calls):
        _resume(game, client)
        state = _resume(game, client)
        assert not _resume(game, client).four_week_summaries and len(calls) == 2
        source = None
        if change == "story":
            state.day_history[0]["event_description"] = "她找到了一份旧合同。"
        elif change == "branch":
            point = get_game_db().create_save_point(game, user, state)
            source, _ = SavePointRepository().select_save_point(point, user)
        else:
            set_feature(FLAG, False)
        assert get_game_db().save_game_progress(game, state, restore=source)
        saved = _resume(game, client)
        assert saved.four_week_summaries[0]["summary"] == ACCEPTED
        assert len(calls) == 3


@pytest.mark.parametrize("first", ["accepted", "declined", "invalid"])
def test_a_good_answer_is_not_charged_for_invalid_replies(first):
    _, game = _save()
    responses = {"accepted": [], "declined": [_overflow()], "invalid": ["{", "{"]}[first]
    with loopback(*responses, ACCEPTED) as (client, calls):
        for _ in range(4):
            state = _resume(game, client)
        assert len(calls) == len(responses) + 1
        assert state.four_week_summaries[0]["summary"] == ACCEPTED


def test_a_good_period_from_an_earlier_worker_can_still_merge():
    _, game = _save()
    with loopback(ACCEPTED, _overflow(), _overflow()) as (client, calls):
        late = GameLoop(language="zh", ai_generator=client)
        try:
            late.game_id = game
            state = late.load_game(get_game_db().load_game_state(game), resume_workers=False)
            assert late._generate_daily_milestone_summaries(state.day_history[-1])
            _resume(game, client)
            _resume(game, client)
            assert save_daily_enrichment(late, game)
            saved = _resume(game, client)
            assert len(calls) == 3 and saved.four_week_summaries[0]["summary"] == ACCEPTED
        finally:
            late.shutdown()


@pytest.mark.parametrize("second_worker", [False, True])
def test_distinct_rejections_merge_but_replaying_the_save_does_not_spend_a_retry(second_worker):
    _, game = _save()
    replies = [_overflow()] * (2 if second_worker else 1) + [ACCEPTED]
    with loopback(*replies) as (client, calls):
        late = GameLoop(language="zh", ai_generator=client)
        try:
            late.game_id = game
            bind_daily_worker(late, game)
            state = late.load_game(get_game_db().load_game_state(game), resume_workers=False)
            if second_worker:
                _resume(game, client)
            late._process_period(state.day_history[-1], state)
            assert save_daily_enrichment(late, game)
            saved = _resume(game, client)
            assert len(calls) == 2
            assert bool(saved.four_week_summaries) != second_worker
        finally:
            late.shutdown()


@pytest.mark.parametrize("cancel", [True, False])
def test_cancellation_and_provider_errors_do_not_block_recovery(cancel):
    _, game = _save()
    # An unscripted request gets an HTTP 400 from the loopback server.
    with loopback(*([_overflow()] * 2 if cancel else [])) as (client, calls):
        for _ in range(2):
            loop = GameLoop(language="zh", ai_generator=client)
            try:
                loop.game_id = game
                bind_daily_worker(loop, game)
                state = loop.load_game(get_game_db().load_game_state(game), resume_workers=False)
                if cancel:
                    with before_provider_reply(loop, loop.cancel_period_summaries):
                        loop._process_period(state.day_history[-1], state)
                else:
                    loop._process_period(state.day_history[-1], state)
                assert not state.four_week_summaries and not state.four_week_rejections
            finally:
                loop.shutdown()
        assert len(calls) == 2
    with loopback(ACCEPTED) as (client, calls):
        assert _resume(game, client).four_week_summaries[0]["summary"] == ACCEPTED
        assert len(calls) == 1


async def test_deferred_load_observes_the_latest_limit_without_exposing_it():
    user, game = _save()
    with loopback(_overflow(), _overflow(), ACCEPTED) as (client, calls):
        saved = _resume(game, client)
        assert saved.four_week_rejections and "four_week_rejections" not in saved.to_prompt_context()
        loop = GameLoop(language="zh", ai_generator=client)
        try:
            loop.load_game(saved.to_dict(), resume_workers=False)
            session_store.put(game, loop, user)
            loop.defer_daily_workers()
            _resume(game, client)
            async with api_client(user) as api:
                for path in (f"/api/games/{game}", f"/api/games/{game}/state"):
                    response = await api.get(path)
                    assert response.status_code == 200
                    assert "four_week_rejections" not in response.json()["player_state"]
            loop._daily_postprocessor.shutdown(wait=True)
            loop._period_postprocessor.shutdown(wait=True)
            assert not loop.has_deferred_workers and len(calls) == 2
        finally:
            session_store.remove(game, user)
            loop.shutdown()


@pytest.mark.parametrize("change", [
    "event", "next_day", "resume", "source", "branch", "stored", "unverified",
    "disabled", "expired", "yearly", "one_attempt", "different_calendar",
])
def test_late_arrival_can_only_fill_its_own_held_window(change):
    db = get_game_db()
    user, game = _save()
    with loopback(ACCEPTED) as (client, calls), loopback(_overflow(), _overflow()) as (other, posts):
        loop = GameLoop(language="zh", ai_generator=client)
        loop.game_id = game
        bind_daily_worker(loop, game)
        state = loop.load_game(db.load_game_state(game), resume_workers=False)
        latest = []

        def advance():
            _resume(game, other)
            saved = _resume(game, other)
            restore = None
            assert len(saved.four_week_rejections["27"]["attempts"]) == 2
            saved.resume_view = {"phase": "generating", "request_id": "new"}
            saved.established_facts.append({"fact": "新一日开店。"})
            if change == "event":
                saved.current_event_data = {"event_id": "next", "event_description": "她决定再等几天。"}
            elif change == "next_day":
                saved.timeline = build_daily_timeline(start_date="2026-01-01", day_index=29)
                saved.day_history.append(dict(saved.day_history[-1], day_index=28, event_id="d28",
                                              story_date="2026-01-29", summary_milestones=[]))
            elif change == "source":
                saved.day_history[2]["transition_text"] = "那天她没有签字。"
            elif change == "branch":
                point = db.create_save_point(game, user, saved)
                restore, _ = SavePointRepository().select_save_point(point, user)
            elif change == "disabled":
                set_feature(FLAG, False)
            elif change == "expired":
                loop.cancel_period_summaries()
            elif change == "yearly":
                saved.day_history[-1]["summary_milestones"] = ["yearly"]
            elif change == "one_attempt":
                saved.four_week_rejections["27"]["attempts"].pop()
            elif change == "different_calendar":
                saved.timeline = build_daily_timeline(start_date="2025-01-01", day_index=28)
            elif change == "stored":
                saved.four_week_summaries = [dict(start_day=0, end_day=27, timeline_version=2, summary="她另作打算。")]
            assert db.save_game_progress(game, saved, restore=restore)
            latest.append(PlayerState.from_dict(db.load_game_state(game)))

        try:
            if change == "unverified":
                state.four_week_summaries = [dict(start_day=0, end_day=27, timeline_version=2, summary=ACCEPTED)]
                advance()
                assert not save_daily_enrichment(loop, game)
            else:
                with before_provider_reply(loop, advance):
                    loop._process_period(state.day_history[-1], state)
            previous, = latest
            saved = PlayerState.from_dict(db.load_game_state(game))
            assert len(posts) == 2 and len(calls) == int(change != "unverified")
            assert state.resume_view is None and len(state.day_history) == 28
            if change in ("event", "next_day", "resume"):
                assert saved.four_week_summaries and saved.four_week_summaries[0]["summary"] == ACCEPTED
                assert not saved.four_week_rejections
                previous.four_week_summaries = saved.four_week_summaries
                previous.four_week_rejections.clear()
            assert saved.to_dict() == previous.to_dict()
        finally:
            loop.shutdown()


@contextmanager
def _pending_save(request, loop, state, *, flushed):
    """Pause the worker at a real SQLite writer or immediately before commit."""
    engine = request.getfixturevalue("db_engine")
    owner = current_thread()
    saving, release = Event(), Event()
    emitter, signal = (Session, "after_flush") if flushed else (engine, "before_cursor_execute")

    def observe_save(*_):
        if current_thread() is not owner:
            saving.set()
            if flushed:
                assert release.wait(4)

    event.listen(emitter, signal, observe_save)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with engine.connect() as writer:
                if not flushed:
                    writer.exec_driver_sql("BEGIN IMMEDIATE")
                job = pool.submit(loop._process_period, state.day_history[-1], state)
                try:
                    assert saving.wait(3) and not job.done()
                    yield
                    assert not job.done()
                finally:
                    release.set()
            job.result(timeout=4)
    finally:
        event.remove(emitter, signal, observe_save)


@pytest.mark.parametrize("session", ["current", "removed", "reattached", "same_chapter", "after_flush"])
def test_late_arrival_checks_original_session_after_waiting_for_writer(request, session):
    db = get_game_db()
    user, game = _save()
    with loopback(ACCEPTED) as (client, calls), loopback(_overflow(), _overflow()) as (other, posts):
        loop = GameLoop(language="zh", ai_generator=client)
        loop.game_id = game
        bind_daily_worker(loop, game)
        state = loop.load_game(db.load_game_state(game), resume_workers=False)
        session_store.put(game, loop, user)
        original = loop._period_cancelled
        try:
            _resume(game, other)
            newer = _resume(game, other)
            assert len(newer.four_week_rejections["27"]["attempts"]) == 2
            if session != "same_chapter":
                newer.resume_view = {"phase": "generating", "request_id": "later"}
                assert db.save_game_progress(game, newer)
            before = snapshots(game)
            with _pending_save(request, loop, state, flushed=session == "after_flush"):
                assert loop._approved_period is not None
                if session != "current":
                    assert session_store.remove(game, user) and original.is_set()
                if session in ("reattached", "same_chapter", "after_flush"):
                    session_store.put(game, loop, user)
                    assert loop._period_cancelled is not original and not loop._period_cancelled.is_set()
            assert loop._approved_period is None and len(calls) == 1 and len(posts) == 2
            after = snapshots(game)
            if session == "current":
                assert len(after) == len(before) + 1
                assert after[-1]["four_week_summaries"][0]["summary"] == ACCEPTED
                assert after[-1]["resume_view"] == before[-1]["resume_view"]
            else:
                assert after == before
                if session == "same_chapter":
                    assert save_daily_enrichment(loop, game)
                    assert not snapshots(game)[-1]["four_week_summaries"]
                    assert state.four_week_rejections == newer.four_week_rejections
                assert not state.four_week_summaries
        finally:
            session_store.remove(game, user)
            loop.shutdown()


@pytest.mark.parametrize("session", ["current", "removed", "reattached", "disabled"])
@pytest.mark.parametrize("flushed", [False, True])
def test_decline_needs_a_live_owner_at_commit(request, session, flushed):
    db = get_game_db()
    user, game = _save()
    with loopback(_overflow(), _overflow(), ACCEPTED) as (client, calls):
        first = _resume(game, client)
        assert len(first.four_week_rejections["27"]["attempts"]) == 1
        loop = GameLoop(language="zh", ai_generator=client)
        loop.game_id = game
        bind_daily_worker(loop, game)
        state = loop.load_game(db.load_game_state(game), resume_workers=False)
        session_store.put(game, loop, user)
        original = loop._period_cancelled
        try:
            before = snapshots(game)
            with _pending_save(request, loop, state, flushed=flushed):
                assert loop._approved_period is None
                if session == "disabled":
                    set_feature(FLAG, False)
                if session in ("removed", "reattached"):
                    assert session_store.remove(game, user) and original.is_set()
                if session == "reattached":
                    session_store.put(game, loop, user)
                    assert loop._period_cancelled is not original and not loop._period_cancelled.is_set()
            assert len(calls) == 2 and not state.four_week_summaries
            if session != "current":
                assert snapshots(game) == before
                assert state.four_week_rejections == first.four_week_rejections
                if session == "reattached":
                    assert save_daily_enrichment(loop, game)
            set_feature(FLAG, True)
            saved = _resume(game, client)
            if session == "current":
                assert len(calls) == 2 and len(saved.four_week_rejections["27"]["attempts"]) == 2
                assert not saved.four_week_summaries
            else:
                assert len(calls) == 3 and saved.four_week_summaries[0]["summary"] == ACCEPTED
                assert not saved.four_week_rejections
        finally:
            session_store.remove(game, user)
            loop.shutdown()


def test_late_decline_has_no_cross_chapter_authority():
    db = get_game_db()
    _, game = _save()
    with loopback(_overflow()) as (client, calls):
        loop = GameLoop(language="zh", ai_generator=client)
        loop.game_id = game
        bind_daily_worker(loop, game)
        try:
            state = loop.load_game(db.load_game_state(game), resume_workers=False)
            newer = state.model_copy(deep=True)
            newer.resume_view = {"phase": "generating", "request_id": "later"}
            assert db.save_game_progress(game, newer)
            before = snapshots(game)
            loop._process_period(state.day_history[-1], state)
            assert len(calls) == 1 and snapshots(game) == before
            assert not state.four_week_rejections and not state.four_week_summaries
        finally:
            loop.shutdown()


@pytest.mark.parametrize("operation", ["disabled", "normal", "manual", "declined"])
def test_worker_cannot_restore_a_stale_retry_counter(operation):
    db = get_game_db()
    _, game = _save()
    earlier = PlayerState.from_dict(db.load_game_state(game))
    with loopback(_overflow(), _overflow()) as (client, calls):
        previous = _resume(game, client)
        loop = GameLoop(language="zh", ai_generator=client)
        loop.game_id = game
        bind_daily_worker(loop, game)
        try:
            state = loop.load_game(previous.to_dict(), resume_workers=False)
            old = previous.four_week_rejections["27"]["attempts"]
            assert len(old) == 1
            # Another writer saved its copy without this marker on the same branch.
            assert db.save_game_progress(game, earlier)
            assert not db.load_game_state(game).get("four_week_rejections")
            if operation == "declined":
                loop._process_period(state.day_history[-1], state)
            else:
                set_feature(FLAG, operation != "disabled")
                if operation == "manual":
                    with pytest.raises(ValueError, match="incomplete_period_summary"):
                        loop._generate_daily_milestone_summaries(state.day_history[-1])
                    assert state.four_week_rejections == previous.four_week_rejections
                assert save_daily_enrichment(loop, game)
            saved = PlayerState.from_dict(db.load_game_state(game))
            assert len(calls) == (2 if operation in ("manual", "declined") else 1)
            if operation == "declined":
                current = saved.four_week_rejections["27"]["attempts"]
                assert len(current) == 1 and current != old
            else:
                assert not saved.four_week_rejections
        finally:
            loop.shutdown()

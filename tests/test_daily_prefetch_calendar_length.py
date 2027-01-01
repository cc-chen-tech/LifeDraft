"""A first weekly load and the next chapter's listening preference have separate authorities."""

import pytest
from sqlalchemy import event as sql_event

from config.feature_flags import reset_features, set_feature
from src.database.models import DailyRecommendedPrefetch, GameState, SessionLocal
from src.database.singletons import get_game_db
from src.game.scheduled_events import ScheduledEvent
from src.game.story_edit import story_source_digest
from src.services import daily_recommended_prefetch as prefetch
from src.services.daily_recommended_prefetch_repository import DailyRecommendedPrefetchRepository
from tests import story_snapshot_fixture, test_daily_chapter_prefetch as chapters
from tests.story_round_transport import round_transport
from tests.test_daily_recommended_prefetch import _next_event

pytestmark = pytest.mark.integration
db_engine = story_snapshot_fixture.db_engine
game = chapters.game


@pytest.fixture(autouse=True)
def calendar_features():
    set_feature("daily_timeline_v2", True)
    set_feature("daily_listening_length", True)
    set_feature("daily_choice_payoff", True)
    set_feature("daily_recommended_prefetch", True)
    set_feature("daily_recommended_tts_prefetch", False)
    set_feature("daily_world_projection_v1", False)
    try:
        yield
    finally:
        reset_features()


def _choose_visible_menu(game):
    # The migration and republish cases deliberately share an event id and
    # revision with a different menu. Bind the action to the displayed version.
    digest = story_source_digest(game.current_event, game.player_state.save_branch)
    return chapters._choose(game, source_digest=digest)


@pytest.mark.parametrize("case", ["ready", "selected", "recover", "settled", "changed", "branch"])
def test_first_weekly_prefetch_respects_both_the_saved_chapter_and_the_listening_setting(game, db_engine, case):
    state = game.player_state
    state.timeline = state.timeline_version = None
    state.current_event_data["story_date"] = ""
    state.scheduled_events = [
        ScheduledEvent(description="签订租约", scheduled_date="2024-01-02", parties=["林默"]).to_dict()
    ]
    assert get_game_db().save_game_progress(game.game_id, state)
    raw = chapters._saved(game)
    loaded = game.load_game(raw, resume_workers=False)
    assert not raw["timeline"] and loaded.timeline["current_date"] == "2024-01-01"
    # A different session changed the setting without writing a calendar checkpoint.
    chapters._change(game, "listen", live=False)
    pending = []
    task_id = prefetch.ensure_daily_recommended_prefetch(
        game_id=game.game_id, user_id=None, game_loop=game, submitter=pending.append,
    )
    assert task_id and len(pending) == 1
    if case in {"selected", "recover"}:
        assert not _choose_visible_menu(game)["prefetch_hit"]
        if case == "recover":
            pending.clear()
            probe = prefetch.probe_demanded_prefetch(
                game_id=game.game_id, game_loop=game, submitter=pending.append,
            )
            assert probe.pending and len(pending) == 1

    set_feature("daily_recommended_prefetch", False)
    writes = []

    def before_publication(connection, cursor, statement, *args):
        if writes or not statement.startswith("UPDATE games SET updated_at = updated_at"):
            return
        writes.append(True)
        if case == "changed":
            chapters._change(game, "standard", live=False)
        elif case in {"settled", "branch"}:
            if case == "settled":
                raw["decision_history"] = [{"week": 0, "round": 0, "choice": "已关闭书店"}]
            else:
                raw["save_branch"] = "b" * 32
            with SessionLocal.begin() as db:
                db.add(GameState(game_id=game.game_id, week=0, age=20, state_json=raw))

    sql_event.listen(db_engine, "before_cursor_execute", before_publication)
    try:
        with round_transport(_next_event().model_dump_json()) as (_, args, _, requests, _):
            game.ai_generator.ai_client = args["option_generator"].client
            pending[0]()
    finally:
        sql_event.remove(db_engine, "before_cursor_execute", before_publication)
    assert writes == [True] and len(requests) == 1
    if case in {"settled", "changed", "branch"}:
        assert chapters._saved(game) == raw
        with SessionLocal() as db:
            task = db.get(DailyRecommendedPrefetch, task_id)
            assert task.status == "invalidated" and task.error_code == "source_mismatch"
            assert task.next_event_json is None
        return
    if case == "ready":
        assert chapters._saved(game) == raw
        # Only the background job ran across the pause. A new choice
        # must not consume warmed content while prefetch is disabled.
        set_feature("daily_recommended_prefetch", True)
        assert _choose_visible_menu(game)["prefetch_hit"]
    saved = chapters._saved(game)
    assert saved["current_event_data"]["published_chapter_length"] == "listen"
    assert saved["current_event_data"]["story_date"] == "2024-01-02"
    assert [row["choice_option_index"] for row in saved["day_history"]] == [1]
    assert saved["day_history"][0]["event_description"] == raw["current_event_data"]["event_description"]
    with SessionLocal() as db:
        assert db.get(DailyRecommendedPrefetch, task_id).status == "consumed"


@pytest.mark.parametrize("change", ["listen", "standard", "story", "branch", "payoff"])
def test_late_enqueue_cannot_cancel_the_current_lease(game, db_engine, change):
    set_feature("daily_recommended_tts_prefetch", True)
    if change == "standard":
        chapters._change(game, "listen")
    winner = []

    def enqueue_newer(connection, cursor, statement, *args):
        # The old request has already copied its menu and read its length.
        # Suspend it during the independent narration settings lookup.
        if winner or "FROM voice_reading_settings" not in statement:
            return
        if change in {"listen", "standard"}:
            chapters._change(game, change)
        elif change == "payoff":
            set_feature("daily_choice_payoff", False)
        else:
            if change == "story":
                game.current_event.event_description = "林默发现房东在合同里加了一条新约定。"
                game.player_state.current_event_data = game.current_event.model_dump()
            else:
                game.player_state.save_branch = "c" * 32
            with SessionLocal.begin() as db:
                db.add(GameState(game_id=game.game_id, week=0, age=20, state_json=game.player_state.to_dict()))
        winner.append(chapters._claim(game))

    pending = []
    sql_event.listen(db_engine, "before_cursor_execute", enqueue_newer)
    try:
        late = prefetch.ensure_daily_recommended_prefetch(
            game_id=game.game_id, user_id=7, game_loop=game, submitter=pending.append,
        )
    finally:
        sql_event.remove(db_engine, "before_cursor_execute", enqueue_newer)
    [(task_id, token)] = winner
    with SessionLocal.begin() as db:
        task = db.get(DailyRecommendedPrefetch, task_id)
        assert (task.status, task.error_code, task.lease_token) == ("processing", None, token)
        assert db.query(DailyRecommendedPrefetch).filter_by(game_id=game.game_id).count() == 1
        assert DailyRecommendedPrefetchRepository(db).mark_story_ready(
            task_id, token, _next_event().model_dump(mode="json"),
        )
    assert late is None and not pending
    if change == "story":
        with pytest.raises(ValueError, match="stale_event_revision"):
            chapters._choose(game)
    assert _choose_visible_menu(game)["prefetch_hit"]
    assert [row["choice_option_index"] for row in chapters._saved(game)["day_history"]] == [1]

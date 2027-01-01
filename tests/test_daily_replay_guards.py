"""Replay guards at the scheduled SDK boundary and both SQLite cache reads."""

from copy import deepcopy

import pytest

from config.feature_flags import set_feature
from src.ai.daily_replay import repeats_daily_story
from src.ai.daily_scene import daily_records
from src.ai.long_story_context import LongStoryContextBuilder
from src.ai.models import EventOption, GameEvent
from src.ai.story_exceptions import StoryGenerationFailure
from src.ai.story_generator import StoryGenerator
from src.database.models import Game, GameState
from src.game.daily_timeline import build_daily_timeline, migrate_legacy_state
from src.game.daily_writing_history import writing_days
from src.game.game_loop import GameLoop
from src.game.round.daily_choice_processor import project_daily_choice
from src.game.scheduled_events import ScheduledEvent
from src.game.state import PlayerState
from src.services.daily_recommended_prefetch import (
    _candidate_after_choice,
    _promote_demanded_prefetch,
    _validate_prefetch_event_date,
    _worker_has_source,
    canonical_prefetch_fingerprint,
    consume_ready_prefetch,
    probe_demanded_prefetch,
    resolve_choice_prefetch,
)
from src.services.daily_recommended_prefetch_repository import DailyRecommendedPrefetchRepository
from tests.story_round_transport import round_settings, round_transport
from tests.test_daily_recommended_prefetch import _event, _state

pytestmark = pytest.mark.unit

YESTERDAY = (
    "林默把社区书店的账册摊在柜台上，逐页写下这一年的进货价和退货日期。"
    "最后一笔租金月底到期，可存折上的钱只够付一半。街口有人在找铺面，"
    "只要今天把钥匙交出去，那笔转让费就能抵掉欠款。"
    "门口挤满了等着借书的孩子，几个邻居听说店要关，主动提出可以出钱，"
    "条件是每笔开销都得拿给大家看。林默从抽屉里找出那份租约，"
    "房东在电话里问他，今晚到底过不过来交钥匙，还要不要继续租下这间店？"
)
TODAY = "林默邀来的邻居当场凑齐了租金。房东签下续租单，催他定下交账的日子。"


@pytest.fixture(autouse=True)
def _settings():
    with round_settings():
        set_feature("daily_choice_payoff", True)
        yield


@pytest.fixture
def loop():
    game = GameLoop(language="zh", quality_level="expert")
    try:
        yield game
    finally:
        game.shutdown()


def _branch():
    state, event = _state(), _event()
    event.event_description = YESTERDAY
    event.options[1].likely_choice = True
    state.current_event_data = event.model_dump()
    tomorrow = project_daily_choice(state, event, option_index=1).state
    return state, event, tomorrow


def _candidate(source, story=TODAY):
    return GameEvent(
        event_id="renewal", story_date="2026-08-14", event_description=story,
        options=[
            source.options[1],
            EventOption(text="每月公开账本", effects={"mood": 1}),
            EventOption(text="推选管账的邻居", effects={"energy": -2}),
        ],
    )


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("replay", [False, True])
def test_scheduled_retries_only_the_duplicate_body_and_repairs_just_the_menu(loop, enabled, replay):
    set_feature("daily_choice_payoff", enabled)
    _, source, today = _branch()
    today.scheduled_events = [
        ScheduledEvent(description="签订租约", scheduled_date="2026-08-14", parties=["林默"]).to_dict()
    ]
    fresh = _candidate(source)
    payloads = [fresh.model_dump_json()]
    if replay:
        payloads.insert(0, _candidate(source, YESTERDAY).model_dump_json())
    with round_transport(*payloads) as (_, args, _, requests, chunks):
        loop.ai_generator.ai_client = args["option_generator"].client
        loop.player_state = today
        event = loop.generate_round_event(stream_callback=chunks.append)
    expected = YESTERDAY if replay and not enabled else TODAY
    assert len(requests) == (2 if enabled and replay else 1)
    assert event.event_description == today.current_event_data["event_description"] == expected
    assert chunks == [expected]
    labels = [option.text for option in event.options]
    assert len(labels) == 3 and sum(o.likely_choice for o in event.options) == 1
    # Daily menus already avoid replaying the chosen action even when the prose guard is off.
    assert source.options[1].text not in labels
    assert {o.text for o in fresh.options[1:]} <= set(labels)


def test_exhausted_scheduled_replays_publish_nothing_and_leave_the_promise_pending(loop):
    _, source, today = _branch()
    today.scheduled_events = [
        ScheduledEvent(description="签订租约", scheduled_date="2026-08-14", parties=["林默"]).to_dict()
    ]
    previous = today.to_dict()
    repeated = _candidate(source, YESTERDAY).model_dump_json()
    with round_transport(*([repeated] * 6)) as (_, args, tracker, requests, chunks):
        loop.ai_generator.ai_client = args["option_generator"].client
        loop.player_state = today
        with pytest.raises(StoryGenerationFailure) as caught:
            loop.generate_round_event(stream_callback=chunks.append)
    assert len(requests) == tracker.budget.prose_call_limit
    assert any(f.code == "REPEATED_CONTENT" for f in caught.value.findings)
    assert not chunks and today.to_dict() == previous


def _ready(db, state, event, candidate):
    game = Game(initial_state={})
    db.add(game)
    db.flush()
    repo = DailyRecommendedPrefetchRepository(db)
    task = repo.enqueue(
        game_id=game.game_id, user_id=None, event_id=event.event_id,
        revision=event.revision, day_index=state.timeline["day_index"], option_index=1,
        state_fingerprint=canonical_prefetch_fingerprint(state, event),
    )
    token = repo.claim(task.prefetch_id)
    assert token and repo.mark_story_ready(task.prefetch_id, token, candidate.model_dump(mode="json"))
    db.commit()
    return repo, task


@pytest.mark.parametrize("case", ["foreign", "local", "legacy", "foreign_first", "foreign_last"])
def test_writing_replay_and_long_context_use_only_the_active_branch(case):
    _, _, projected = _branch()
    projected.save_branch = "current"
    native = projected.day_history[0]
    if case != "legacy":
        native["save_branch"] = "other" if case == "foreign" else "current"
    if case in {"foreign_first", "foreign_last"}:
        foreign = dict(native, save_branch="other", event_id="cancelled", choice="离开书店")
        projected.day_history.insert(0 if case == "foreign_first" else 1, foreign)
    before = deepcopy(projected.to_dict())
    expected = [] if case == "foreign" else [native["choice"]]
    prompt = projected.to_prompt_context()
    assert "save_branch" not in prompt
    assert all("save_branch" not in row for row in prompt["day_history"])
    for snapshot in (before, prompt):
        assert [row["choice"] for row in daily_records(snapshot)] == expected
        assert repeats_daily_story(YESTERDAY, snapshot) == bool(expected)
        assert repeats_daily_story(YESTERDAY, snapshot, source_story=TODAY) == bool(expected)
    builder = LongStoryContextBuilder()
    for source in (projected, before, prompt):
        assert repeats_daily_story(YESTERDAY, source) == bool(expected)
        prefix = builder.build(source).history_prefix
        assert (native["choice"] in prefix) == bool(expected)
        assert "离开书店" not in prefix
    model = StoryGenerator._build_world_model_from_state_dict(before)
    assert (native["choice"] in model.soft_context) == bool(expected)
    assert projected.to_dict() == before
    set_feature("daily_choice_payoff", False)
    assert daily_records(projected.to_prompt_context()) == before["day_history"]


@pytest.mark.parametrize("case", ["foreign", "local", "legacy", "foreign_first", "foreign_last"])
def test_prefetch_selects_the_latest_entry_on_the_active_branch(loop, db_session, case):
    state, event, projected = _branch()
    state.save_branch = projected.save_branch = "current"
    candidate = _candidate(event)
    _, task = _ready(db_session, state, event, candidate)
    native = projected.day_history[0]
    if case != "legacy":
        native["save_branch"] = "other" if case == "foreign" else "current"
    if case in {"foreign_first", "foreign_last"}:
        foreign = dict(
            native, save_branch="other", event_id="cancelled", recommendation_selected=False
        )
        projected.day_history.insert(0 if case == "foreign_first" else 1, foreign)
    db_session.add(GameState(game_id=task.game_id, week=0, age=20, state_json=projected.to_dict()))
    db_session.commit()
    loop.player_state = projected
    expected = (None, "source_mismatch") if case == "foreign" else (candidate, None)
    assert _candidate_after_choice(task, loop) == expected
    game = db_session.get(Game, task.game_id)
    assert _worker_has_source(db_session, task, game, state, event, length="standard") == (case != "foreign")


@pytest.mark.parametrize("revision", [0, -1, True, "1"])
@pytest.mark.parametrize("copies", [1, 2])
def test_native_rows_need_a_positive_revision_when_supplied(revision, copies):
    _, _, projected = _branch()
    native = projected.day_history[0]
    native["revision"] = native["world_projection_identity"]["revision"] = revision
    projected.day_history = [deepcopy(native) for _ in range(copies)]
    assert not daily_records(projected.to_dict())
    assert not repeats_daily_story(YESTERDAY, projected)


def test_demand_probe_ignores_a_foreign_trailing_choice(story_edit_db, db_session, loop):
    state, event, projected = _branch()
    state.save_branch = projected.save_branch = "current"
    native = projected.day_history[0]
    native["save_branch"] = "current"
    projected.day_history.append(dict(native, save_branch="other", recommendation_selected=False))
    game = Game(initial_state={})
    db_session.add(game)
    db_session.flush()
    repo = DailyRecommendedPrefetchRepository(db_session)
    task = repo.enqueue(
        game_id=game.game_id, user_id=None, event_id=event.event_id, revision=event.revision,
        day_index=0, option_index=1, state_fingerprint=canonical_prefetch_fingerprint(state, event),
    )
    task.demanded = True
    db_session.flush()
    assert repo.claim(task.prefetch_id)
    db_session.commit()
    loop.game_id = game.game_id
    loop.player_state = projected
    probe = probe_demanded_prefetch(game_id=game.game_id, game_loop=loop)
    assert probe.pending and probe.task_id == task.prefetch_id


@pytest.mark.parametrize("same_branch", [True, False])
def test_prefetch_promotion_rechecks_the_saved_branch_even_for_identical_choices(
    story_edit_db, db_session, loop, same_branch,
):
    set_feature("daily_recommended_prefetch", False)
    state, event, projected = _branch()
    state.save_branch = projected.save_branch = "current"
    _, task = _ready(db_session, state, event, _candidate(event))
    task.demanded = True
    saved = projected.to_dict()
    if not same_branch:
        saved["save_branch"] = "rewound"
    db_session.add(GameState(game_id=task.game_id, week=0, age=20, state_json=saved))
    db_session.commit()
    loop.game_id = task.game_id
    loop.player_state = projected
    assert _promote_demanded_prefetch(
        task_id=task.prefetch_id, game_id=task.game_id, game_loop=loop,
    ) is same_branch
    assert (loop.current_event is not None) == same_branch
    assert loop.player_state.save_branch == "current"


def test_foreign_weekly_fallback_cannot_supply_missing_daily_prose():
    state, _, _ = _branch()
    state.save_branch = "current"
    state.decision_history = [
        {"event": YESTERDAY, "choice": "交还钥匙", "save_branch": "other"}
    ]
    assert not repeats_daily_story(YESTERDAY, state)
    assert not repeats_daily_story(YESTERDAY, state.to_prompt_context())
    state.decision_history[0]["save_branch"] = "current"
    assert repeats_daily_story(YESTERDAY, state)
    assert repeats_daily_story(YESTERDAY, state.to_prompt_context())


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("duplicate", [False, True])
def test_prefetch_checks_committed_prose_on_both_reads(loop, db_session, enabled, duplicate):
    set_feature("daily_choice_payoff", enabled)
    state, event, projected = _branch()
    candidate = _candidate(event, YESTERDAY if duplicate else TODAY)
    repo, task = _ready(db_session, state, event, candidate)
    hit = resolve_choice_prefetch(
        repo, game_id=task.game_id, state=state, event=event, option_index=1,
    )
    loop.player_state = projected
    demanded, reason = _candidate_after_choice(task, loop)
    if enabled and duplicate:
        assert hit.next_event is demanded is None
        assert hit.invalid_reason == reason == "repeated_content"
        assert not consume_ready_prefetch(db_session, hit)
    else:
        # One recurring action alone must never erase valid cached prose.
        _validate_prefetch_event_date(projected, candidate, language="zh")
        assert hit.next_event == demanded == candidate
        assert consume_ready_prefetch(db_session, hit)


@pytest.mark.parametrize("change", ["conflict", "wrong_identity", "retracted_mirror"])
def test_demanded_prefetch_uses_the_same_committed_day_as_the_writer(loop, db_session, change):
    state, event, projected = _branch()
    candidate = _candidate(event)
    _, task = _ready(db_session, state, event, candidate)
    day = projected.day_history[-1]
    if change == "wrong_identity":
        day["world_projection_identity"]["event_id"] = "another"
    else:
        mirror = dict(day, event_id="another", choice="交还钥匙")
        if change == "retracted_mirror":
            mirror["status"] = "retracted"
        projected.day_history.insert(0, mirror)
    loop.player_state = projected
    result = _candidate_after_choice(task, loop)
    expected = (candidate, None) if change == "retracted_mirror" else (None, "source_mismatch")
    assert result == expected


@pytest.mark.parametrize("source", ["yesterday", "opening", "retracted", "short", "weekly"])
def test_cache_write_compares_only_substantial_accepted_daily_prose(source):
    _, event, projected = _branch()
    day = projected.day_history[-1]
    if source != "yesterday":
        day["event_description"] = TODAY
    if source == "opening":
        projected.character_settings["opening_story"] = YESTERDAY
    elif source == "retracted":
        projected.day_history.insert(0, dict(day, status="retracted", event_description=YESTERDAY))
    elif source == "weekly":
        projected.round_history = [{"event_description": YESTERDAY}]
        projected.last_round_full_story = YESTERDAY
    elif source == "short":
        day["event_description"] = YESTERDAY[:159]
    candidate = _candidate(event, YESTERDAY[:159] if source == "short" else YESTERDAY)
    if source in {"yesterday", "opening"}:
        with pytest.raises(RuntimeError, match="repeated_content"):
            _validate_prefetch_event_date(projected, candidate, language="zh")
    else:
        _validate_prefetch_event_date(projected, candidate, language="zh")


@pytest.mark.parametrize("old_day", [0, 1])
def test_pre_choice_cache_includes_current_story_inside_the_ordinary_30_day_window(db_session, old_day):
    state, event, _ = _branch()
    state.timeline = build_daily_timeline(start_date="2026-07-14", day_index=30)
    state.day_history = [
        {"day_index": i, "event_description": "晨光下的书店。" if i != old_day else YESTERDAY}
        for i in range(30)
    ]
    event.event_description = "林默打算去街口贴一张启事。"
    state.current_event_data = event.model_dump()
    candidate = _candidate(event, YESTERDAY)
    repo, task = _ready(db_session, state, event, candidate)
    raw = state.to_dict()
    raw["timeline"]["day_index"] = "30"
    hit = resolve_choice_prefetch(repo, game_id=task.game_id, state=raw, event=event, option_index=1)
    assert hit.next_event == (candidate if old_day == 0 else None)
    assert raw["timeline"]["day_index"] == "30" and len(raw["day_history"]) == 30


@pytest.mark.parametrize("raw", [False, True])
@pytest.mark.parametrize("source", ["migrated", "current", "withdrawn", "fresh"])
def test_cache_reads_agree_when_a_weekly_story_shares_the_pending_menu_date(
    loop, db_session, source, raw,
):
    event = _event()
    event.story_date = ""
    event.options[1].likely_choice = True
    if source == "current":
        event.event_description = YESTERDAY
    # A missing weekly round projects to the same date without answering round zero.
    old = {
        "week": 0, "round": None, "choice": "去书店等消息",
        "event_description": YESTERDAY if source in {"migrated", "withdrawn"} else TODAY,
    }
    if source == "withdrawn":
        old["status"] = "retracted"
    state = PlayerState.from_dict(migrate_legacy_state({
        "week": 0, "current_round": 0, "round_history": [old],
        "current_event_data": event.model_dump(),
    }))
    event = GameEvent.model_validate(state.current_event_data)
    assert state.day_history[0]["story_date"] == event.story_date
    projected = project_daily_choice(state, event, option_index=1).state
    candidate = _candidate(event, YESTERDAY)
    candidate.story_date = projected.timeline["current_date"]
    repo, task = _ready(db_session, state, event, candidate)
    initial = state.to_dict() if raw else state
    before = deepcopy(state.to_dict())
    hit = resolve_choice_prefetch(
        repo, game_id=task.game_id, state=initial, event=event, option_index=1,
    )
    loop.player_state = projected
    expected = (None, "repeated_content") if source in {"migrated", "current"} else (candidate, None)
    assert _candidate_after_choice(task, loop) == expected
    assert (hit.next_event, hit.invalid_reason) == expected
    assert (initial if raw else initial.to_dict()) == before


@pytest.mark.parametrize("change", ["identical", "revision", "date", "index", "menu", "prose", "summary", "no_id"])
def test_exact_persisted_copy_is_one_day_but_two_versions_are_ambiguous(loop, db_session, change):
    state, event, projected = _branch()
    candidate = _candidate(event)
    _, task = _ready(db_session, state, event, candidate)
    row = projected.day_history[-1]
    other = deepcopy(row)
    if change == "revision":
        other["revision"] += 1
    elif change == "date":
        other["story_date"] = "2055-05-05"
    elif change == "index":
        other["choice_option_index"] = True
    elif change == "menu":
        other["options"][0]["text"] = "另一个没有选的行动"
    elif change == "prose":
        other["event_description"] += "另有约定。"
    elif change == "summary":
        other["summary"] = "另有约定。"
    elif change == "no_id":
        other.pop("event_id")
    projected.day_history.insert(0, other)
    loop.player_state = projected
    before = deepcopy(projected.day_history)
    result = _candidate_after_choice(task, loop)
    days = writing_days(projected.timeline, projected.day_history)
    if change == "identical":
        assert result == (candidate, None)
        assert len(days) == 1 and days[0]["choice"] == row["choice"]
        with pytest.raises(RuntimeError, match="repeated_content"):
            _validate_prefetch_event_date(projected, _candidate(event, YESTERDAY), language="zh")
    else:
        assert result == (None, "source_mismatch") and not days
    assert projected.day_history == before


@pytest.mark.parametrize(
    "change", ["negative", "overflow", "wrong_text", "invalid_choice", "empty_option", "no_menu"],
)
def test_duplicate_native_receipts_must_prove_the_selected_action(change):
    _, _, projected = _branch()
    day = projected.day_history[-1]
    if change == "negative":
        day["choice_option_index"] = -1
    elif change == "overflow":
        day["choice_option_index"] = len(day["options"])
    elif change == "wrong_text":
        day["choice"] = day["options"][0]["text"]
    elif change == "invalid_choice":
        day["choice"] = 1
    elif change == "empty_option":
        day["options"][1]["text"] = ""
    else:
        day["options"] = {"1": day["options"][1]}
    assert not writing_days(projected.timeline, [day, deepcopy(day)])


def test_legacy_choice_without_a_menu_index_still_reaches_the_writer():
    _, _, projected = _branch()
    old = {"day_index": 0, "event_description": YESTERDAY, "choice": "先去还书"}
    assert writing_days(projected.timeline, [old]) == [old]


@pytest.mark.parametrize("restart", [False, True])
def test_migrated_opening_keeps_legacy_prose_for_scheduled_replay_only(loop, restart):
    state, source, tomorrow = _branch()
    state.current_event_data = None
    state.decision_history = [{"event": YESTERDAY, "choice": "回到凉亭等人"}]
    if restart:
        state.day_history = tomorrow.day_history
    state.scheduled_events = [
        ScheduledEvent(
            description="签订租约", scheduled_date=state.timeline["current_date"], parties=["林默"]
        ).to_dict()
    ]
    payloads = [_candidate(source, story).model_dump_json() for story in (YESTERDAY, TODAY)]
    with round_transport(*payloads) as (_, args, _, requests, chunks):
        loop.ai_generator.ai_client = args["option_generator"].client
        loop.player_state = state
        event = loop.generate_round_event(stream_callback=chunks.append)
    expected = YESTERDAY if restart else TODAY
    assert event.event_description == expected and chunks == [expected]
    assert len(requests) == (1 if restart else 2)
    assert "回到凉亭等人" not in str(requests)

"""Writer views must use settled daily actions without erasing projection lag."""

from copy import deepcopy

import pytest

from config.feature_flags import reset_features, set_feature
from src.ai.models import EventOption, GameEvent
from src.game.daily_timeline import build_daily_timeline, migrate_legacy_state
from src.game.round.daily_choice_processor import project_daily_choice
from src.game.state import PlayerState
from src.game.world_constraint_freshness import build_validation_world_model

pytestmark = pytest.mark.unit


@pytest.fixture(params=[False, True], ids=["legacy", "projection"])
def projection(request):
    set_feature("daily_timeline_v2", True)
    set_feature("daily_choice_payoff", True)
    set_feature("daily_world_projection_v1", request.param)
    try:
        yield request.param
    finally:
        reset_features()


def _settled():
    state = PlayerState(
        player_name="夏淮",
        character_settings={"player_name": "夏淮"},
        timeline_version=2,
        timeline=build_daily_timeline(start_date="2000-01-01", day_index=0),
    )
    event = GameEvent(
        event_id="boat",
        story_date=state.timeline["current_date"],
        event_description="薄荷糖罐落在柜台。窗外起风了。" * 12,
        options=[
            EventOption(text="留下查看借据", effects={"mood": 2}, likely_choice=True),
            EventOption(text="出门寻找船夫", effects={"energy": -2}),
            EventOption(text="独自回家", effects={"knowledge": 1}),
        ],
    )
    state.current_event_data = event.model_dump()
    return project_daily_choice(state, event, option_index=1, language="zh").state


def _render(state):
    before = deepcopy(state.to_dict())
    view = build_validation_world_model(state)
    model = view.world_model
    hard = model.build_constraints_text("zh")
    context = getattr(model, "canonical_tail", "") + view.soft_context
    assert model.continuity_source_state is state
    assert state.to_dict() == before
    return hard, context, view.freshness


@pytest.mark.parametrize(
    "change",
    [
        "superseded", "wrong_date", "future", "revision", "conflict",
        "different_id", "same_id_new_revision", "restart",
    ],
)
def test_disallowed_day_does_not_reappear_from_the_chinese_ledger(projection, change):
    state = _settled()
    day = state.day_history[0]
    if change == "superseded":
        day["status"] = "superseded"
    elif change == "wrong_date":
        day["story_date"] = "2099-02-08"
    elif change == "future":
        day.update(day_index=2, story_date="2000-01-03")
    elif change == "revision":
        day["world_projection_identity"] = {"revision": day["revision"] + 1}
    elif change == "conflict":
        state.day_history.append(dict(day, event_id="other", world_projection_identity=None))
    elif change in {"different_id", "same_id_new_revision"}:
        # A duplicate may copy the first revision's old projection pointer.
        day["world_projection_identity"] = {"event_id": "boat", "revision": day["revision"]}
        sibling = dict(day, revision=day["revision"] + 1, choice="夜间绕行")
        if change == "different_id":
            sibling["event_id"] = "other"
        state.day_history.append(sibling)
    else:
        state.timeline = build_daily_timeline(start_date="2000-01-01", day_index=0)
    state = PlayerState.from_dict(state.to_dict())
    set_feature("daily_choice_payoff", False)
    previous = build_validation_world_model(state.model_copy(deep=True))
    assert "出门寻找船夫" in previous.world_model.build_constraints_text("zh")
    set_feature("daily_choice_payoff", True)
    hard, context, freshness = _render(state)
    assert freshness == previous.freshness
    assert "夏淮" in hard
    assert "出门寻找船夫" not in hard + context
    assert "薄荷糖罐" not in hard + context
    assert "夜间绕行" not in hard + context


@pytest.mark.parametrize(
    ("choice", "index", "expected"),
    [
        ("", 1, ""),
        (None, 0, "留下查看借据"),
        (None, False, ""),
        (None, None, "旧别名"),
        (None, 9, ""),
        ("取回书信", 1, "取回书信"),
    ],
)
def test_only_the_accepted_action_and_current_prose_are_visible(projection, choice, index, expected):
    state = _settled()
    day = state.day_history[0]
    assert day["postprocessing_status"] == "pending"
    day.update(event_description="柜台上多了一封信。", choice_option_index=index, choice_text="旧别名")
    if index is None:
        day.pop("choice_option_index")
    if choice is None:
        day.pop("choice")
    else:
        day["choice"] = choice
    hard, context, _ = _render(PlayerState.from_dict(state.to_dict()))
    for text in (hard, context):
        assert "柜台上多了一封信" in text
        assert "薄荷糖罐" not in text
        for option in ("留下查看借据", "出门寻找船夫", "独自回家", "旧别名", "取回书信"):
            assert (option in text) == (option == expected)


def test_legacy_round_cannot_reseed_a_retracted_day(projection):
    state = PlayerState.from_dict(
        migrate_legacy_state(
            {
                "player_name": "夏淮",
                "week": 1,
                "current_round": 0,
                "round_history": [
                    {"week": 0, "round": 0, "event_description": "水车转了。", "choice": "挥手道别"}
                ],
            }
        )
    )
    hard, context, _ = _render(state)
    assert "挥手道别" in hard and "挥手道别" in context
    state.day_history[0]["status"] = "retracted"
    hard, context, _ = _render(state)
    assert "挥手道别" not in hard + context


def test_anonymous_actions_and_real_current_chapter_survive(projection):
    state = _settled()
    first = {"day_index": 0, "event_description": "纸鸢落在墙外。"}
    state.day_history = [dict(first, choice="推门"), dict(first, choice="捡起纸鸢")]
    state.current_event_data = {"event_id": "boat", "event_description": "船篷掀开了。"}
    hard, context, _ = _render(state)
    assert "出门寻找船夫" not in hard + context
    assert "推门" in context and "捡起纸鸢" in context
    if projection:
        assert "船篷掀开了" in context


def test_hidden_history_does_not_promote_stale_locations():
    set_feature("daily_choice_payoff", True)
    set_feature("daily_world_projection_v1", True)
    try:
        state = _settled()
        state.timeline = build_daily_timeline(start_date="2000-01-01", day_index=0)
        state.day_history[0]["day_index"] = 1
        state.world_projection_state.update(applied_through_day_index=0, pending_from_day_index=None)
        state.world_projection_state["world"]["location_updates"] = [
            {
                "character": "夏淮",
                "location": "柳树湾",
                "region": "江北",
                "source": {"event_id": "source", "revision": 1, "day_index": 0},
            }
        ]
        view = build_validation_world_model(state)
        assert view.freshness.stale_from_day_index == 1
        assert not view.world_model.character_locations
        assert "柳树湾" in view.soft_context
        assert "出门寻找船夫" not in view.world_model.canonical_tail
    finally:
        reset_features()


def test_weekly_history_keeps_its_original_authority(projection):
    state = PlayerState(
        player_name="夏淮",
        week=1,
        round_history=[{"week": 0, "round": 0, "choice": "送去一箱糖果"}],
    )
    view = build_validation_world_model(state)
    assert "送去一箱糖果" in view.world_model.build_constraints_text("zh")


def test_restart_keeps_actual_current_body_when_legacy_id_is_reused():
    set_feature("daily_choice_payoff", True)
    set_feature("daily_world_projection_v1", True)
    try:
        state = _settled()
        state.timeline = build_daily_timeline(start_date="2000-01-01", day_index=0)
        state.current_event_data = {
            "event_id": "boat",
            "revision": state.day_history[0]["revision"],
            "event_description": "船篷掀开了。",
        }
        hard, context, _ = _render(state)
        assert "船篷掀开了" in context
        assert "薄荷糖罐" not in hard + context
    finally:
        reset_features()


def test_validation_diagnostics_append_to_the_full_save(projection):
    from src.ai.consistency_validator import ConsistencyValidator
    from src.ai.story_generator import StoryGenerator

    state = _settled()
    state.day_history[0]["status"] = "superseded"
    source = state.to_dict()
    original = deepcopy(source["continuity_ledger"]["timeline"])
    model = StoryGenerator._build_world_model_from_state_dict(source)
    assert model.continuity_source_state is source
    assert "薄荷糖罐" not in model.build_constraints_text("zh")
    source["continuity_ledger"]["conflicts"].append({"code": "earlier"})
    result = ConsistencyValidator(None).validate_story(
        story_text="夏淮今年九十三岁。",
        world_model=model,
        player_state_dict=source,
        character_settings=state.character_settings,
        language="zh",
        run_ai_validation=False,
    )
    assert not result.passed
    assert source["continuity_ledger"]["timeline"] == original
    assert [row["code"] for row in source["continuity_ledger"]["conflicts"]] == [
        "earlier", "age_mismatch"
    ]


def test_valid_day_survives_a_withdrawn_sibling_and_cleared_mirrors(projection):
    state = _settled()
    day = state.day_history[0]
    state.day_history.append(dict(day, status="superseded", choice="抄近路"))
    day.update(event_description="", full_story="另一版正文", story_text="旧的片段")
    hard, context, _ = _render(state)
    for text in (hard, context):
        assert "出门寻找船夫" in text
        assert not any(word in text for word in ("薄荷糖罐", "抄近路", "另一版正文", "旧的片段"))


@pytest.mark.parametrize("status", ["committed", "retracted", "identity", "new_revision", "new_action"])
def test_withdrawn_source_cannot_assert_a_relationship_or_completed_event(projection, status):
    state = PlayerState(
        player_name="张沅", timeline_version=2,
        timeline=build_daily_timeline(start_date="2026-01-01", day_index=0),
        relationships={"章师傅": 50},
    )
    event = GameEvent(
        event_id="workshop", story_date="2026-01-01", event_description="她想请师父最后带她一次。",
        options=[
            EventOption(text="把钥匙付给章师傅", effects={"relationships": {"章师傅": 5}}, likely_choice=True),
            EventOption(text="回家再想一想", effects={"mood": 2}),
        ],
    )
    state.current_event_data = event.model_dump()
    settled = project_daily_choice(state, event, option_index=0, language="zh").state
    ledger = settled.continuity_ledger
    ledger["completed_events"]["workshop"] = {
        "fact": "转让手续已办理", "subject": "作坊", "source_event_id": "workshop",
    }
    ledger["completed_events"]["initial"] = {
        "fact": "铺面原有契约已签字", "subject": "铺面", "source_event_id": "initial",
    }
    if status in ("new_revision", "new_action"):
        replacement = event.model_copy(deep=True)
        replacement.revision = 2
        if status == "new_revision":
            replacement.event_description = "师父从铺面收走了钥匙。"
        state.current_event_data = replacement.model_dump()
        other = project_daily_choice(state, replacement, option_index=1, language="zh").state
        settled.day_history[0]["status"] = "retracted"
        settled.day_history.append(other.day_history[0])
        settled.relationships = other.relationships
    elif status == "identity":
        settled.day_history[0]["world_projection_identity"] = {"revision": 11}
    else:
        settled.day_history[0]["status"] = status
    hard, context, _ = _render(settled)
    assert "铺面原有契约已签字" in hard
    assert ("转让手续已办理" in hard) is (status == "committed")
    assert ("当前亲密度 55" in hard + context) is (status == "committed")
    if status in ("new_revision", "new_action"):
        assert "回家再想一想" in hard + context


def test_writer_does_not_turn_a_cut_clause_or_choice_into_a_present_fact(projection):
    state = _settled()
    state.day_history[0]["event_description"] = (
        "船夫听见窗响。" * 32 + "准许离港才怪。\n\n船夫收回通行证。"
    )
    hard, _, _ = _render(state)
    assert "船夫听见窗响" not in hard
    assert "船夫收回通行证" in hard
    assert "选择不代表已办成" in hard
    assert hard.count("出门寻找船夫") == 1

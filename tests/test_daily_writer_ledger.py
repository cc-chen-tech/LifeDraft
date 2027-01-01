"""Writer views must use settled daily actions without erasing projection lag."""

from copy import deepcopy

import pytest

from config.feature_flags import reset_features, set_feature
from config.prompts.story_prompts import build_daily_story_mode_constraint, get_round_event_prompt
from src.ai.daily_scene import recent_decisions, writing_choice_outcome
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


@pytest.mark.parametrize("zero", [0, "0"])
def test_legacy_round_cannot_reseed_a_retracted_day(projection, zero):
    state = PlayerState.from_dict(
        migrate_legacy_state(
            {
                "player_name": "夏淮",
                "week": 1,
                "current_round": 0,
                "round_history": [
                    {"week": zero, "round": zero, "event_description": "水车转了。", "choice": "挥手道别"}
                ],
            }
        )
    )
    hard, context, _ = _render(state)
    assert "挥手道别" in hard and "挥手道别" in context
    state.day_history[0]["status"] = "retracted"
    hard, context, _ = _render(state)
    assert "挥手道别" not in hard + context


@pytest.mark.parametrize("status", ["draft", "superseded", "retracted"])
def test_migration_does_not_turn_a_withdrawn_weekly_record_into_an_accepted_choice(projection, status):
    raw = {
        "player_name": "夏淮", "week": 1,
        "round_history": [
            {"week": 0, "event_description": "船到岸了。", "choice": "收好缆绳"},
            {"week": 0, "event_description": "旧稿已撤回。", "choice": "扔掉缆绳", "status": status},
        ],
    }
    original = deepcopy(raw)
    migrated = migrate_legacy_state(raw)
    assert raw == original
    assert migrated["round_history"] == original["round_history"]
    state = PlayerState.from_dict(migrated)
    state = PlayerState.from_dict(state.to_dict())
    assert recent_decisions(state.to_prompt_context()) == [{"event": "船到岸了。", "choice": "收好缆绳"}]
    hard, context, _ = _render(state)
    assert "收好缆绳" in context
    assert "扔掉缆绳" not in hard + context and "旧稿已撤回" not in hard + context


@pytest.mark.parametrize("entry", ["prefix", "world", "scene", "recollection"])
def test_raw_migrated_history_filters_withdrawn_rounds_before_writing(projection, entry):
    from src.ai.daily_recollection import unsupported_yesterday_dialogue
    from src.ai.long_story_context import LongStoryContextBuilder
    from src.ai.story_generator import StoryGenerator

    data = migrate_legacy_state({
        "player_name": "夏淮", "week": 1, "character_settings": {"player_name": "夏淮"},
        "round_history": [
            {"week": 0, "event_description": "船到岸了。", "choice": "收好缆绳"},
            {"week": 0, "event_description": "船夫说了声好。", "choice": "扔掉缆绳", "status": "retracted"},
        ],
    })
    before = deepcopy(data)
    if entry == "prefix":
        text = LongStoryContextBuilder().build(data).history_prefix
    elif entry == "world":
        model = StoryGenerator._build_world_model_from_state_dict(data)
        assert model is not None
        text = model.build_constraints_text("zh") + model.soft_context + getattr(model, "canonical_tail", "")
    elif entry == "scene":
        text = get_round_event_prompt(data, "zh", 0, "", {})
    else:
        assert unsupported_yesterday_dialogue("你昨天说愿意帮忙。", data)
        assert data == before
        return
    assert "收好缆绳" in text
    assert "扔掉缆绳" not in text and "船夫说了声好" not in text
    assert data == before


def test_disabled_payoff_does_not_reseed_a_weekly_ledger_in_the_dict_writer(projection):
    from src.ai.story_generator import StoryGenerator

    data = migrate_legacy_state({
        "player_name": "夏淮", "week": 1, "character_settings": {"player_name": "夏淮"},
        "round_history": [{"week": 0, "round": 0, "event_description": "潮水涨了。", "choice": "收起船桨"}],
    })
    for active in (False, True, False):
        set_feature("daily_choice_payoff", active)
        model = StoryGenerator._build_world_model_from_state_dict(data)
        assert model is not None
        assert ("w0-r0" in model.build_constraints_text("zh")) is active
        assert "收起船桨" in model.soft_context + getattr(model, "canonical_tail", "")


def test_weekly_withdrawals_survive_prompt_trimming_without_moving_to_an_earlier_occurrence(projection):
    same = {"week": 0, "event_description": "有人递来一封信。", "choice": "收好来信"}
    state = PlayerState.from_dict(migrate_legacy_state({
        "player_name": "夏淮", "week": 1,
        "round_history": [
            same, dict(same, choice="寄回旧信", status="superseded"),
            dict(same, status="retracted"),
            dict(same, round="2.0", choice="撕掉纸条", status="draft"),
            dict(same, round=6, choice="折好纸条"),
        ],
    }))
    state.day_history[0]["event_description"] = "她在码头收到了来信。"
    before = deepcopy(state.to_dict())
    assert all("status" not in row for row in before["day_history"])
    data = state.to_prompt_context()
    assert len(data["round_history"]) == 3 and data["round_history"][0]["status"] == "retracted"
    for source in (before, data):
        assert recent_decisions(source) == [
            {"event": "她在码头收到了来信。", "choice": "收好来信"},
            {"event": "有人递来一封信。", "choice": "折好纸条"},
        ]
    hard, context, _ = _render(state)
    assert "她在码头收到了来信。" in context and "折好纸条" in context
    assert "寄回旧信" not in hard + context and "撕掉纸条" not in hard + context
    set_feature("daily_choice_payoff", False)
    original = state.to_prompt_context()
    assert original["day_history"] == before["day_history"]
    assert len(recent_decisions(original)) == 5
    assert state.to_dict() == before


def test_calendar_copy_keeps_missing_and_numbered_positions_distinct_even_for_identical_prose(projection):
    kept = {"week": 0, "event_description": "潮水涨了。", "choice": "收起船桨"}
    data = migrate_legacy_state({"week": 1, "round_history": [
        kept, dict(kept, round=0, status="superseded"),
        dict(kept, week=1, round=None, choice="取出旧船桨", status="draft"),
    ]})
    # Some saved calendars omitted a superseded draft but kept another slot's matching prose.
    data["day_history"].pop(1)
    state = PlayerState.from_dict(data)
    assert recent_decisions(state.to_prompt_context()) == [{"event": "潮水涨了。", "choice": "收起船桨"}]
    hard, context, _ = _render(state)
    assert "收起船桨" in context and "取出旧船桨" not in hard + context


def test_withdrawn_weekly_mirror_cannot_revoke_an_independent_calendar_choice(projection):
    same = {"week": 0, "round": 0, "event_description": "潮水涨了。", "choice": "开闸"}
    data = migrate_legacy_state({
        "week": 1, "round_history": [
            same, dict(same, status="superseded"),
            {"week": 0, "round": 1, "event_description": "河道疏通。", "choice": "撤船", "status": "draft"},
        ],
    })
    data["day_history"][1].update(status="committed", choice="等待退潮", choice_option_index=1)
    state = PlayerState.from_dict(data)
    assert recent_decisions(state.to_prompt_context()) == [
        {"event": "潮水涨了。", "choice": "开闸"}, {"event": "潮水涨了。", "choice": "等待退潮"},
    ]
    hard, context, _ = _render(state)
    assert context.index("开闸") < context.index("等待退潮") and "撤船" not in hard + context


@pytest.mark.parametrize("removed", [0, 2, None])
def test_missing_calendar_copy_does_not_shift_a_revocation_or_restore_a_cleared_draft(projection, removed):
    same = dict(week=0, round=0, event_description="潮水涨了。")
    rows = [
        dict(same, choice="撤回A", status="superseded"),
        dict(same, choice="接受B"),
        dict(same, choice="草稿C", status="draft"),
    ]
    if removed is None:
        rows = [dict(same, choice="撤回A", status="retracted")]
    data = migrate_legacy_state({"week": 1, "round_history": rows})
    if removed is None:
        data["day_history"][0]["choice"] = ""
    else:
        data["day_history"].pop(removed)
    state = PlayerState.from_dict(data)
    expected = [] if removed is None else [{"event": "潮水涨了。", "choice": "接受B"}]
    for view in (data, state.to_prompt_context()):
        assert recent_decisions(view) == expected
    hard, context, _ = _render(state)
    assert "撤回A" not in hard + context and "草稿C" not in hard + context
    assert ("潮水涨了。" in context) is (removed is not None)


@pytest.mark.parametrize("field", ["round_history", "decision_history", "story_history"])
def test_weekly_choice_alias_follows_its_own_occurrence_before_history_is_trimmed(projection, field):
    from src.ai.long_story_context import LongStoryContextBuilder
    from src.services.life_history import life_history

    rows = [dict(week=0, round=0, event_description=text) for text in ("云开。", "雨停。")]
    rows[1].update(week="00", round="0.0")
    raw = {"week": 1, "round_history": rows}
    answers = raw.setdefault(field, [dict(week=0, round=0), dict(week=0, round=0)])
    answers[0]["choice_text"], answers[1]["choice_text"] = "登山", "出发"
    state = PlayerState.from_dict(migrate_legacy_state(raw))
    before = deepcopy(state.to_dict())
    assert [d["choice_text"] for d in life_history(state)] == ["登山", "出发"]
    for data in (before, state.to_prompt_context(recent_rounds=1, recent_decisions=1)):
        assert [row["choice"] for row in recent_decisions(data)] == ["登山", "出发"]
        prefix = LongStoryContextBuilder().build(data).history_prefix
        assert prefix.index("登山") < prefix.index("出发")
    _, context, _ = _render(state)
    assert context.index("登山") < context.index("出发")
    assert state.to_dict() == before
    state.day_history[0].update(choice="改走水路")
    state.day_history[1].update(event_description="")
    assert [row["choice"] for row in recent_decisions(state.to_prompt_context())] == ["改走水路", ""]
    state.day_history[0].pop("choice")
    state.day_history[0].update(choice_option_index=0, options=[{"text": "渡江"}])
    assert [row["choice"] for row in recent_decisions(state.to_prompt_context())] == ["渡江", ""]


@pytest.mark.parametrize("source", ["canonical", "round_history", "story_history", "split"])
@pytest.mark.parametrize("tail", ["original", "她拒签了。", "", None])
def test_writer_uses_the_current_migrated_ending_and_only_its_own_opening(projection, source, tail):
    from src.ai.story_generator import StoryGenerator
    from src.game.daily_writing_history import project_weekly_days
    from src.services.life_history import life_history

    row = dict(week=0, choice="读信")
    raw = {"week": 1, "round_history": [row]}
    if source == "canonical":
        row.update(event_description="她拿出信。", story_continuation="她签了字。")
    elif source == "round_history":
        row.update(story_text="她拿出信。", continuation="她签了字。")
    elif source == "story_history":
        raw["story_history"] = [dict(week=0, story="她拿出信。", continuation="她签了字。")]
    else:
        row.update(story_continuation="她签了字。")
        raw["story_history"] = [dict(week=0, story="她拿出信。")]
    data = migrate_legacy_state(raw)
    if tail != "original":
        data["day_history"][0]["story_continuation"] = tail
    state = PlayerState.from_dict(data)
    before = deepcopy(state.to_dict())
    expected = life_history(state)[0]["story_text"]
    ending = "她签了字。" if tail == "original" else tail
    assert expected.replace("\n", "") == "她拿出信。" + (ending or "")
    prompt_state = state.to_prompt_context()
    assert project_weekly_days(prompt_state["day_history"], prompt_state) == prompt_state["day_history"]
    for view in (data, prompt_state):
        assert recent_decisions(view) == [{"event": expected, "choice": "读信"}]
        assert StoryGenerator._committed_round_stories(view, "") == [expected]
        instruction = build_daily_story_mode_constraint(view, {}, "zh")
        assert expected in instruction
        assert ("昨日已包含选择后的正文" in instruction) is bool(ending)
        assert ("她签了字。" in instruction) is (tail == "original")
    hard, context, _ = _render(state)
    assert expected in context
    assert ("她签了字。" in hard + context) is (tail == "original")
    assert state.to_dict() == before


@pytest.mark.parametrize("body", ["她退回了信。", "", None])
def test_migrated_calendar_prose_edits_survive_without_the_weekly_original(projection, body):
    data = migrate_legacy_state({"week": 1, "round_history": [
        dict(week=0, event_description="她拿出信。", story_continuation="她签了字。", choice="读信")
    ]})
    data.pop("round_history")
    data["day_history"][0].update(event_description=body, story_continuation="她拒签了。")
    expected = "\n".join(filter(None, (body, "她拒签了。")))
    assert recent_decisions(data) == [{"event": expected, "choice": "读信"}]
    data["day_history"][0].update(status="retracted")
    assert recent_decisions(data) == []


@pytest.mark.parametrize("field", ["story_history", "decision_history"])
@pytest.mark.parametrize("other", [
    dict(event_id="old", revision=1, story="旧稿，船已破裂。"),
    dict(event_id="old", story="潮水涨了。"),
    dict(event_id="accepted", revision=1),
    dict(story_text="旧稿，船已破裂。"),
    dict(continuation="船已破裂。"),
    dict(event="船已破裂..."),
    dict(event="潮水...", event_id="accepted", revision=2),
])
def test_weekly_mirror_cannot_supply_a_choice_from_a_different_version(projection, field, other):
    row = dict(week=0, round=0, event_id="accepted", revision=2, event_description="潮水涨了。")
    if "continuation" in other:
        row.update(story_continuation="船还在。")
    data = migrate_legacy_state({"week": 1, "round_history": [row], field: [
        dict(other, week=0, round=0, choice="弃船"),
    ]})
    state = PlayerState.from_dict(data)
    matches = other.get("event") == "潮水..."
    for view in (data, state.to_prompt_context()):
        assert [entry["choice"] for entry in recent_decisions(view)] == ["弃船" if matches else ""]
        assert writing_choice_outcome(view) is matches
    hard, context, _ = _render(state)
    assert "潮水涨了。" in context and "船已破裂" not in hard + context
    assert ("弃船" in context) is matches


@pytest.mark.parametrize("other", [dict(event_id="old"), dict(revision=1)])
def test_weekly_decision_must_agree_with_the_mirror_supplying_the_story(projection, other):
    data = migrate_legacy_state({
        "week": 1,
        "round_history": [dict(week=0, round=0)],
        "story_history": [dict(week=0, round=0, event_id="accepted", revision=2, story="潮水涨了。")],
        "decision_history": [dict(other, week=0, round=0, choice_text="弃船")],
    })
    assert recent_decisions(data) == [{"event": "潮水涨了。", "choice": ""}]


def test_incompatible_legacy_excerpts_cannot_identify_the_same_weekly_action(projection):
    data = migrate_legacy_state({
        "week": 1,
        "round_history": [dict(week=0, round=0, event="潮水涨了...")],
        "decision_history": [dict(week=0, round=0, event="小舟破裂...", choice_text="弃船")],
    })
    assert not recent_decisions(data)[0]["choice"]


@pytest.mark.parametrize("missing", ["decision_history", "round_history"])
def test_trimmed_mirrors_cannot_reassign_an_ambiguous_weekly_choice(projection, missing):
    raw = {
        "week": 1,
        "round_history": [dict(week=0, round=0, event_description=text) for text in ("云开。", "雨停。")],
        "decision_history": [dict(week=0, round=0, choice_text=text) for text in ("登山", "出发")],
    }
    raw[missing].pop()
    state = PlayerState.from_dict(migrate_legacy_state(raw))
    actual = recent_decisions(state.to_dict())
    assert [row["choice"] for row in actual] == [""] * len(raw["round_history"])
    assert recent_decisions(state.to_prompt_context(recent_rounds=1, recent_decisions=1)) == actual


def test_another_weekly_slot_and_a_real_daily_settlement_can_share_a_date(projection):
    from src.services.life_history import life_history

    raw = {"week": 0, "current_round": 2, "round_history": [
        dict(week=0, round=2, event_id="blank", event_description="旧稿。"),
        dict(week=0, round=6, event_description="留存令。", choice_text="留存"),
    ]}
    menu = GameEvent(event_id="replacement", event_description="新令。",
                     options=[dict(text=text, effects={}) for text in ("执行", "等一等")])
    saved = migrate_legacy_state(dict(raw, current_event_data=menu.model_dump()))
    saved["day_history"] = migrate_legacy_state(raw)["day_history"]
    live = PlayerState.from_dict(saved)
    state = project_daily_choice(live, GameEvent.model_validate(live.current_event_data), option_index=0).state
    state = PlayerState.from_dict(state.to_dict())
    assert [row["choice_text"] for row in life_history(state)] == ["留存", "执行"]
    data = state.to_prompt_context()
    assert [row["choice"] for row in recent_decisions(data)] == ["留存", "执行"]
    assert not writing_choice_outcome(data)
    hard, context, _ = _render(state)
    assert context.index("留存") < context.index("执行") and "旧稿" not in hard + context
    native = state.day_history[-1]
    outdated = state.model_copy(deep=True)
    outdated.day_history[0]["story_date"] = "1980-01-01"
    data = outdated.to_prompt_context()
    assert [row["choice"] for row in recent_decisions(data)] == ["执行"]
    assert writing_choice_outcome(data)
    hard, context, _ = _render(outdated)
    assert "执行" in context and "留存" not in hard + context
    state.day_history.append(dict(native, event_id="other", choice="另一个版本"))
    hard, context, _ = _render(state)
    assert "执行" not in hard + context and "另一个版本" not in hard + context


def test_weekly_ledger_loses_old_relationship_even_if_the_day_copy_was_removed(projection):
    from src.game.continuity_ledger import ContinuityLedger
    from src.ai.story_generator import StoryGenerator

    ledger = ContinuityLedger()
    ledger.record_committed_event(
        event_id="w0-r0", week=0, round_number=0, date_info={}, summary="", story_text="信物烧掉了。",
        choice="弄丢信物", fact_updates=[dict(subject="盟友", category="relationship", fact="盟友翻脸")],
    )
    assert "盟友翻脸" in ledger.build_constraints_text("zh")
    data = migrate_legacy_state({
        "player_name": "夏淮", "week": 1, "character_settings": {"player_name": "夏淮"},
        "round_history": [
            dict(week=0, round=0, event_description="信物烧掉了。", choice="弄丢信物", status="superseded"),
            dict(week=0, round=0, event_description="信物还在。", choice="留下信物"),
        ], "continuity_ledger": ledger.to_dict(),
    })
    data["day_history"].pop(0)
    state = PlayerState.from_dict(data)
    hard, context, _ = _render(state)
    assert "留下信物" in context and "盟友翻脸" not in hard + context
    model = StoryGenerator._build_world_model_from_state_dict(state.to_prompt_context(recent_rounds=1))
    assert model is not None
    assert "盟友翻脸" not in model.build_constraints_text("zh") + model.soft_context


@pytest.mark.parametrize("number", [" 0 ", "00", "0.0", 0.0])
def test_shared_migrated_date_preserves_accepted_numeric_spellings(projection, number):
    state = PlayerState.from_dict(migrate_legacy_state({
        "player_name": "夏淮", "week": 1,
        "round_history": [
            {"week": 0, "round": number, "event_description": "看见堤岸。", "choice": "系住小船"},
            {"week": 0, "round": 0, "event_description": "桥上有人。", "choice": "请人带路"},
        ],
    }))
    data = state.to_prompt_context()
    assert [row["choice"] for row in recent_decisions(data)] == ["系住小船", "请人带路"]
    assert not writing_choice_outcome(data)
    state.continuity_ledger = {
        "timeline": [{"event_id": "w0-r0"}],
        "mutable_states": {"relationships": {
            "船夫": {"source_event_id": "w0-r0", "fact": "船夫认出了失主"},
        }},
    }
    hard, context, _ = _render(state)
    assert context.index("系住小船") < context.index("请人带路")
    assert "w0-r0" not in hard and "船夫认出了失主" not in hard + context


def _migrated_rounds(first_numbered=False):
    first = {"week": 0, "event_description": "她在河堤捡到一只纸船。", "choice": "拆开纸船"}
    if first_numbered:
        first["round"] = "0"
    return PlayerState.from_dict(migrate_legacy_state({
        "player_name": "夏淮", "week": 1, "current_round": 0,
        "round_history": [
            first, {"week": 0, "event_description": "纸上写着地址。", "choice": "去找失主"},
        ],
    }))


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("first_numbered", [False, True])
def test_migrated_rounds_share_a_date_without_sharing_an_action_or_ledger_id(projection, lang, first_numbered):
    state = _migrated_rounds(first_numbered)
    assert [day["event_id"] for day in state.day_history] == ["day:0", "day:0"]
    before = deepcopy(state.to_dict())
    data = state.to_prompt_context()
    assert recent_decisions(data) == [
        {"event": "她在河堤捡到一只纸船。", "choice": "拆开纸船"},
        {"event": "纸上写着地址。", "choice": "去找失主"},
    ]
    assert not writing_choice_outcome(data)
    instruction = build_daily_story_mode_constraint(data, {}, lang)
    assert ("未确认的选择" if lang == "zh" else "unconfirmed choice") in instruction
    assert "拆开纸船" not in instruction and "去找失主" not in instruction
    prompt = get_round_event_prompt(data, lang, 0, "", {}, daily_instructions=instruction)
    hard, context, _ = _render(state)
    for text in (prompt, context):
        assert text.index("拆开纸船") < text.index("去找失主")
    assert ("拆开纸船" in hard) is first_numbered
    assert "去找失主" not in hard
    assert state.to_dict() == before


def test_migrated_rounds_do_not_admit_conflicting_native_versions_or_old_character_state(projection):
    state = _migrated_rounds()
    first, second = state.day_history
    first["postprocessing"] = {"narrative": {"narrative_memory": {
        "characters": [{"name": "夏淮", "intention": "弃船远行"}],
    }}}
    state.continuity_ledger = {
        "timeline": [{"event_id": "day:0"}, {"event_id": "w0-rNone"}],
        "mutable_states": {"relationships": {
            "船夫": {"source_event_id": "day:0", "fact": "船夫起了疑心"},
            "邻居": {"source_event_id": "w0-rNone", "fact": "邻居已经离开"},
        }},
    }
    state.world_projection_state["world"]["location_updates"] = [{
        "character": "夏淮", "location": "白石埠", "source": {"day_index": 0, "event_id": "day:0"},
    }]
    native = dict(day_index=0, event_id="day:0", story_date=first["story_date"], choice="翻过院墙")
    state.day_history = [
        first, native, dict(native, revision=2, choice="从后门溜走"), second,
        dict(second, status="draft", choice="藏起信纸"),
    ]
    data = state.to_prompt_context()
    assert [d["choice"] for d in recent_decisions(data)] == ["拆开纸船", "去找失主"]
    hard, context, _ = _render(state)
    prompt = get_round_event_prompt(data, "zh", 0, "", {})
    for stale in ("翻过院墙", "从后门溜走", "藏起信纸", "船夫起了疑心", "邻居已经离开", "弃船远行", "白石埠"):
        assert stale not in hard + context + prompt
    assert "拆开纸船" in context and "去找失主" in context


@pytest.mark.parametrize("status", ["committed", "retracted"])
@pytest.mark.parametrize("stored_id", ["w0-r0", "later-event"])
def test_reused_weekly_slot_cannot_identify_a_specific_migrated_round(projection, status, stored_id):
    state = _migrated_rounds(first_numbered=True)
    first, second = state.day_history
    state.day_history.insert(1, dict(first, choice="送到驿站", status=status))
    state.continuity_ledger = {
        "timeline": [{"event_id": stored_id}],
        "mutable_states": {"relationships": {
            "船夫": {"source_event_id": "w0-r0", "fact": "船夫认出了失主"},
        }},
    }
    hard, context, _ = _render(state)
    assert context.index("拆开纸船") < context.index(second["choice"])
    assert ("送到驿站" in context) is (status == "committed")
    assert "w0-r0" not in hard and "船夫认出了失主" not in hard + context


def test_ledger_does_not_reuse_a_weekly_id_without_the_raw_archive():
    from src.game.continuity_ledger import ContinuityLedger
    from src.game.daily_writing_history import writing_days

    state = _migrated_rounds(first_numbered=True)
    state.day_history[1]["legacy_round"] = 0
    ledger = ContinuityLedger({"timeline": [{"event_id": "w0-r0"}]})
    ledger.project_writing_days(writing_days(state.timeline, state.day_history))
    assert not ledger.timeline


def test_shared_legacy_date_uses_current_fields_and_only_settled_occurrences(projection):
    state = _migrated_rounds()
    first, second = state.day_history
    state.day_history.extend([
        dict(first, choice="先去问路", story_date="2000-02-01"),
        dict(second, choice="追上船夫", status="retracted"),
        dict(second, choice="明日再看", day_index=1, story_date=state.timeline["current_date"]),
    ])
    first.update(event_description="岸边有一张信纸。", choice="展开信纸")
    second.update(event_description="", choice="", choice_text="旧别名",
                  choice_option_index=0, options=[{"text": "未选路线"}])
    data = state.to_prompt_context()
    assert recent_decisions(data) == [
        {"event": "岸边有一张信纸。", "choice": "展开信纸"},
        {"event": "", "choice": ""},
    ]
    hard, context, _ = _render(state)
    assert "岸边有一张信纸。" in context and "展开信纸" in context
    for stale in ("先去问路", "追上船夫", "明日再看", "旧别名", "未选路线", "去找失主", "纸船", "写着地址"):
        assert stale not in hard + context
    set_feature("daily_choice_payoff", False)
    assert [d["choice"] for d in recent_decisions(data)] == ["展开信纸", "", "先去问路", "追上船夫", "明日再看"]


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

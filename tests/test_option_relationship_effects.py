"""Keep a checked choice when just one relationship effect has no recipient."""

import json

import pytest

from config.feature_flags import set_feature
from src.ai.models import EventOption
from src.ai.round_options import RoundOptionRecovery
from src.game.round.daily_choice_processor import project_daily_choice
from src.game.state import PlayerState
from src.observability.story_delivery import delivery_scope
from tests.story_round_transport import round_settings, round_transport

pytestmark = pytest.mark.unit

CASES = {
    "zh": (
        "林岚在照相馆找到了底片。周谨付清欠款，收下收据，请她决定相册的去处。",
        "周谨",
        "摄影助理",
        ["请周谨派摄影助理把相册还给家属", "把相册寄到报馆", "封存相册，等家属自己来取"],
    ),
    "en": (
        "Mara found the negatives. Leon paid the wages and left the album in her hands.",
        "Leon",
        "studio assistant",
        [
            "Ask Leon to send the album with a studio assistant",
            "Donate the prints to the library",
            "Return the negatives to the family",
        ],
    ),
}


@pytest.mark.parametrize("protected", [False, True])
@pytest.mark.parametrize("lang", ["zh", "en"])
def test_one_unverified_delta_cannot_regenerate_prose_or_replace_the_menu(protected, lang, caplog):
    story, name, extra, labels = CASES[lang]
    options = [
        {
            "text": labels[0],
            "effects": {"energy": -2, "relationships": {name: 2, extra: 1}},
            "likely_choice": True,
        },
        {"text": labels[1], "effects": {"knowledge": 1, "relationships": {extra: -1}}},
        {"text": labels[2], "effects": {"mood": 1, "relationships": {name: -2}}},
    ]
    review = json.dumps({"issues": [], "should_retry": False})
    reply = json.dumps({"options": options}, ensure_ascii=False)
    with round_settings(), round_transport(
        story, review, reply, language=lang
    ) as session, delivery_scope(None, "daily") as delivery:
        set_feature("protect_narrative_candidates", protected)
        generate, args, tracker, requests, chunks = session
        args["character_settings"]["relationships"] = {
            "key_people": [{"name": name, "role": "同学"}]
        }
        event = generate(**args)
        assert [o.text for o in event.options] == labels
        assert [o.likely_choice for o in event.options] == [True, False, False]
        assert [o.effects for o in event.options] == [
            {"energy": -2, "relationships": {name: 2}},
            {"knowledge": 1},
            {"mood": 1, "relationships": {name: -2}},
        ]
        assert event.event_description == story == "".join(chunks)
        assert len(requests) == 3
        assert delivery.counts.option_repaired and not delivery.counts.option_fallback
        assert (tracker.prose_calls, tracker.validation_calls, tracker.option_calls) == (1, 1, 1)
        assert extra not in caplog.text and story not in caplog.text
        state = PlayerState(
            player_name=args["player_state"]["player_name"],
            life_vision="Keep the studio open",
            age=28,
            energy=50,
            knowledge=50,
            mood=50,
            timeline_version=2,
            timeline=args["player_state"]["timeline"],
            next_age_day=365,
            character_settings=args["character_settings"],
            relationships={name: 50},
        )
        projection = project_daily_choice(state, event, option_index=0, language=lang)
        assert projection.record["choice"] == labels[0]
        assert (
            projection.record["effects_requested"]
            == projection.record["effects_applied"]
            == event.options[0].effects
        )
        assert projection.state.energy == 48
        assert projection.state.relationships == {name: 52}
        assert projection.state.timeline["day_index"] == 2
        repeated = project_daily_choice(projection.state, event, option_index=0, language=lang)
        assert repeated.state == projection.state
        assert repeated.record == projection.record
        assert state.energy == 50 and state.relationships == {name: 50}
        assert extra not in projection.record["options"][1]["effects"].get("relationships", {})


def test_a_repair_does_not_turn_an_unsafe_label_or_empty_effect_into_an_option():
    story, name, extra, _ = CASES["zh"]
    menu = RoundOptionRecovery(story, "zh", None, ["林岚", name])
    options = [
        EventOption(text="请张医生寄出相册", effects={"mood": 1, "relationships": {extra: 2}}),
        EventOption(text="当面归还相册", effects={"relationships": {extra: -2}}),
        EventOption(text="点击结束回合", effects={"energy": 1, "relationships": {extra: -1}}),
    ]
    assert not menu.prepare_daily_options(options, {"player_name": "林岚"})
    assert not menu.screen(options)
    assert all(extra in o.effects["relationships"] for o in options)


def test_cast_and_existing_story_evidence_remain_valid_when_a_sibling_delta_is_removed():
    menu = RoundOptionRecovery("林岚请陈平医生把收据递给周谨。", "zh", None, ["林岚", "陈平"])
    option = EventOption(
        text="当面归还收据", effects={"relationships": {"陈平": 1, "平医生": 4, "周谨": 2}}
    )
    (option,) = menu.prepare_daily_options([option], {"player_name": "林岚"})
    assert option.effects == {"relationships": {"陈平": 1, "周谨": 2}}
    assert menu.screen([option]) == [option]


def test_canonical_recipient_and_known_role_survive_the_same_repair():
    people = [{"name": "周谨", "role": "老同学"}]
    settings = {"relationships": {"key_people": people}}
    menu = RoundOptionRecovery("底片找到了。", "zh", settings, ["林岚", "周谨"])
    option = EventOption(text="把底片交还", effects={"relationships": {"老同学": 2, "摄影助理": 1}})
    (option,) = menu.prepare_daily_options([option], {"player_name": "林岚"})
    assert option.effects == {"relationships": {"周谨": 2}}
    assert menu.prepare_daily_options([option], {"player_name": "林岚"}) == [option]


@pytest.mark.parametrize("protected", [False, True])
@pytest.mark.parametrize("limited,preset", [(False, True), (True, False), (True, True)])
def test_only_saved_names_offered_by_the_menu_receive_their_own_effect(protected, limited, preset):
    story, name, extra, labels = CASES["zh"]
    options = [
        {
            "text": labels[0],
            "effects": {"energy": -2, "relationships": {extra: 1}},
            "likely_choice": True,
        },
        {"text": labels[1], "effects": {"knowledge": 1}},
        {"text": labels[2], "effects": {"mood": 1}},
    ]
    review = json.dumps({"issues": [], "should_retry": False})
    reply = json.dumps({"options": options}, ensure_ascii=False)
    with round_settings(), round_transport(story, review, reply) as session, delivery_scope(
        None, "daily"
    ) as delivery:
        set_feature("protect_narrative_candidates", protected)
        set_feature("daily_choice_payoff", limited)
        generate, args, tracker, requests, chunks = session
        if preset:
            args["character_settings"]["relationships"] = {
                "key_people": [{"name": name, "role": "同学"}]
            }
        args["player_state"]["relationships"] = {extra: 0, name: 50}
        event = generate(**args)
        offered = not (limited and preset)
        assert (extra in requests[2]["messages"][-1]["content"]) == offered
        assert event.options[0].text == labels[0]
        assert event.options[0].effects == (
            {"energy": -2, "relationships": {extra: 1}} if offered else {"energy": -2}
        )
        assert len(requests) == 3 and tracker.prose_calls == 1 and tracker.option_calls == 1
        assert delivery.counts.option_repaired == (not offered)
        assert not delivery.counts.option_fallback
        assert "".join(chunks) == story
        assert args["player_state"]["relationships"] == {extra: 0, name: 50}
        state = PlayerState(
            player_name="林岚",
            life_vision="开一家自己的照相馆",
            age=28,
            energy=50,
            knowledge=50,
            mood=50,
            timeline_version=2,
            timeline=args["player_state"]["timeline"],
            next_age_day=365,
            character_settings=args["character_settings"],
            relationships={extra: 0, name: 50},
        )
        projected = project_daily_choice(state, event, option_index=0)
        assert projected.state.relationships == {extra: int(offered), name: 50}


def _menu(first, effects, last):
    return json.dumps(
        {
            "options": [
                {"text": first, "effects": effects},
                {"text": "把相册寄给家属", "effects": {"knowledge": 1}, "likely_choice": True},
                {"text": last, "effects": {"energy": -1}},
            ]
        },
        ensure_ascii=False,
    )


@pytest.mark.parametrize("path", ["edit", "round", "protected"])
@pytest.mark.parametrize(
    "unsafe,effects",
    [
        (False, {"relationships": {"陌生姓名": 2}}),
        (True, {"relationships": {"陌生姓名": 2}, "mood": 1}),
        (True, {"relationships": {"医生": 2}}),
        (False, {"relationships": {"陈平": "2"}}),
        (True, {"mood": 1, "relationships": {"陈平": "2"}}),
        (True, {"mood": 1, "relationships": {"陈平": True}}),
        (False, None),
        (False, False),
        (False, []),
        (False, {"relationships": {"陈平": True}}),
        (False, {"relationships": {}}),
    ],
)
def test_failed_effect_repair_replaces_just_one_choice_before_publication(path, unsafe, effects):
    story = "林岚在旧仓库找到相册，家属提出索还相册，报馆也想收购。"
    doctor = isinstance(effects, dict) and bool({"医生", "陈平"}.intersection(effects.get("relationships", {})))
    if doctor:
        story = "陈平替她打开仓库。" + story
    first = "请张医生归还相册" if unsafe else "在报馆公开相册"
    reply = _menu(first, effects, "把相册交到馆藏室")
    supplement = '{"options":[{"text":"先核对相册里的落款","effects":{"mood":1}}]}'
    initial = [] if path == "edit" else [story, '{"issues":[],"should_retry":false}']
    with round_settings(), round_transport(*initial, reply, supplement) as session:
        set_feature("protect_narrative_candidates", path == "protected")
        generate, args, tracker, requests, _ = session
        if doctor:
            args["character_settings"]["relationships"] = {
                "key_people": [{"name": "陈平", "role": "医生"}]
            }
        if path == "edit":
            event = args["option_generator"].generate_options_only(
                story,
                args["player_state"],
                args["character_settings"],
                generation_tracker=tracker,
                allow_contextual_fallback=False,
            )
        else:
            event = generate(**args)
        assert len(requests) == 2 + len(initial)
        assert tracker.option_calls == 2 and tracker.prose_calls == int(bool(initial))
        assert event.event_description == story
        assert [o.text for o in event.options] == [
            "把相册寄给家属", "把相册交到馆藏室", "先核对相册里的落款",
        ]
        assert [o.likely_choice for o in event.options] == [True, False, False]
        assert all("relationships" not in o.effects for o in event.options)


@pytest.mark.parametrize("protected", [False, True])
@pytest.mark.parametrize(
    "deltas,second,expected",
    [
        ({"陈平": 1, "平医生": 4}, False, {"陈平": 1}),
        ({"平医生": 4, "陈平": 1}, False, {"陈平": 1}),
        ({"陈平": 1, "医生": 4}, False, {"陈平": 1}),
        ({"张医生": 4}, False, {}),
        ({"医生": 2}, False, {"陈平": 2}),
        ({"医生": 2}, True, {}),
        ({"陈平": 1, "医生": 4}, True, {"陈平": 1}),
    ],
)
def test_daily_scores_only_resolve_whole_unambiguous_roles_without_overwriting_names(
    protected, deltas, second, expected
):
    story = "林岚请陈平医生安排手术，替家人缴清费用，随后收拾好相册。"
    people = [{"name": "陈平", "role": "医生"}]
    if second:
        people.append({"name": "周谨", "role": "医生"})
    reply = _menu("当面核对单据", {"mood": 1, "relationships": deltas}, "带家人回去休息")
    with round_settings(), round_transport(story, '{"issues":[],"should_retry":false}', reply) as session:
        set_feature("protect_narrative_candidates", protected)
        generate, args, tracker, requests, _ = session
        args["character_settings"]["relationships"] = {"key_people": people}
        event = generate(**args)
        assert event.options[0].text == "当面核对单据"
        assert event.options[0].effects == {"mood": 1, **({"relationships": expected} if expected else {})}
        assert tracker.option_calls == 1 and len(requests) == 3


@pytest.mark.parametrize("protected", [False, True])
@pytest.mark.parametrize("source", ["hidden", "key", "family"])
def test_daily_scores_distinguish_hero_from_explicit_namesake_even_in_main_scene(protected, source):
    story = "林岚找回了旧相册，决定先把收据送到报馆。"
    reply = _menu("林岚亲自递交收据", {"mood": 1, "relationships": {"林岚": 3}}, "请人代送原件")
    with round_settings(), round_transport(story, '{"issues":[],"should_retry":false}', reply) as session:
        set_feature("protect_narrative_candidates", protected)
        generate, args, tracker, requests, _ = session
        args["player_state"]["relationships"] = {"林岚": 50, "林岚雨": 51}
        namesake = {"name": "林岚", "role": "掌柜"}
        if source == "family":
            args["character_settings"]["family"] = {"family_members": [namesake]}
        if source == "key":
            args["character_settings"]["relationships"] = {"key_people": [namesake]}
        event = generate(**args)
        assert event.options[0].text == "林岚亲自递交收据"
        assert event.options[0].effects == (
            {"mood": 1} if source == "hidden" else {"mood": 1, "relationships": {"林岚": 3}}
        )
        assert len(requests) == 3 and tracker.option_calls == 1


@pytest.mark.parametrize("protected", [False, True])
def test_daily_relationship_evidence_agrees_with_the_final_check(protected):
    menu = RoundOptionRecovery("Mara gave the album to Weiß.", "en", None, ["Mara"])
    option = EventOption(
        text="Bring receipts to the shop",
        effects={"mood": 1, "relationships": {"WEISS": 2}},
        likely_choice=True,
    )
    repaired = menu.prepare_daily_options(
        [option], {"player_name": "Mara", "timeline": {"version": 2}}, screen_all=protected,
    )
    assert repaired == [option.model_copy(update={"effects": {"mood": 1}})]


@pytest.mark.parametrize("limited", [False, True])
def test_due_event_only_scores_the_prompt_cast_without_replacing_the_story(limited):
    from src.game.daily_timeline import build_daily_timeline
    from src.game.round.event_generator import RoundEventGenerator
    from tests.test_story_policy_shadow_contract import local_provider

    story = "林岚在照相馆找到了底片。周谨付清欠款，收下收据，请她决定相册的去处。"
    state = PlayerState(
        player_name="林岚", age=28, timeline_version=2,
        timeline=build_daily_timeline(start_date="2026-04-10", day_index=1),
        relationships={"陌生姓名": 50, "周谨": 50},
        character_settings={"relationships": {"key_people": [{"name": "周谨", "role": "同学"}]}},
    )
    effects = {"mood": 1, "relationships": {"周谨": 2, "陌生姓名": 2}}
    data = json.loads(_menu("亲自把相册交给家属", effects, "把相册交到馆藏室"))
    response = json.dumps({"event_description": story, **data}, ensure_ascii=False)
    with round_settings(), local_provider(response) as (gen, calls):
        set_feature("daily_choice_payoff", limited)
        engine = RoundEventGenerator(lambda: state, gen, lambda: "zh", None, None, None)
        event = engine._generate_scheduled_event(
            [{"description": "结清欠款", "parties": ["周谨"]}], state,
        )
    assert event is not None and event.event_description == story and len(calls) == 1
    assert "陌生姓名" not in calls[0]["messages"][-1]["content"]
    assert [o.text for o in event.options] == [o["text"] for o in data["options"]]
    expected = {"mood": 1, "relationships": {"周谨": 2}}
    assert event.options[0].effects == expected
    assert project_daily_choice(state, event, option_index=0, language="zh").record["effects_applied"] == expected


def test_weekly_screen_retains_unicode_case_insensitive_evidence():
    from src.ai.models import GameEvent
    from src.ai.option_generator import OptionGenerator

    menu = RoundOptionRecovery("Mara gave the album to Weiß.", "en", None, ["Mara"])
    option = EventOption(text="Bring receipts to the shop", effects={"relationships": {"WEISS": 2}})
    assert menu.screen([option]) == [option]
    event = GameEvent(
        event_id="test", event_description=menu.story,
        options=[option, EventOption(text="Take the album home", effects={"mood": 1})],
    )
    issues = OptionGenerator.validate_options_consistency(event, menu.story, ["Mara"], "en")
    assert any("WEISS" in issue for issue in issues)


@pytest.mark.parametrize("limited", [False, True])
@pytest.mark.parametrize("name", ["荷花巷", "朋友"])
def test_preset_score_restrictions_apply_to_place_mentions_and_generic_words(limited, name):
    story = "周谨在荷花巷等候。林岚给他看了相册。"
    reply = _menu("在报馆公开相册", {"knowledge": 1, "relationships": {name: 2}}, "把相册交到馆藏室")
    with round_settings(), round_transport(reply) as (_, args, tracker, requests, _):
        set_feature("daily_choice_payoff", limited)
        state = args["player_state"]
        state["relationships"] = {"周谨": 0, name: 10}
        settings = {"relationships": {"key_people": [{"name": "周谨", "role": "同窗"}]}}
        event = args["option_generator"].generate_options_only(
            story, state, settings, generation_tracker=tracker, allow_contextual_fallback=False,
        )
        prompt = requests[0]["messages"][-1]["content"]
        roster = prompt.split("【可用人物列表】\n", 1)[1].splitlines()[0]
        assert (name in roster) == (not limited)
        assert "周谨" in roster and len(requests) == 1
        assert event.options[0].effects == (
            {"knowledge": 1} if limited else {"knowledge": 1, "relationships": {name: 2}}
        )


@pytest.mark.parametrize(
    "scores,expected",
    [
        ({"leon": 1, "Doctor": 4}, {"Leon": 1}),
        ({"Doctor": 4, "LEON": 1}, {"Leon": 1}),
        ({"leon": 2, "LEON": -2}, {}),
        ({"LEON": -2, "leon": 2}, {}),
        ({"LEON": 2, "leon": 2}, {"Leon": 2}),
        ({"Doctor": 2, "Leon": -1}, {"Leon": -1}),
    ],
)
def test_alias_order_cannot_decide_the_delta_or_disqualify_a_sibling(scores, expected):
    settings = {"relationships": {"key_people": [{"name": "Leon", "role": "doctor"}]}}
    story, _, _, labels = CASES["en"]
    options = [
        {"text": labels[0], "effects": {"mood": 1, "relationships": scores}, "likely_choice": True},
        {"text": labels[1], "effects": {"relationships": {"LEON": 3}}},
        {"text": labels[2], "effects": {"energy": 1}},
    ]
    with round_settings(), round_transport(json.dumps({"options": options}), language="en") as session:
        _, args, tracker, requests, _ = session
        event = args["option_generator"].generate_options_only(
            story, args["player_state"], settings, language="en",
            generation_tracker=tracker, allow_contextual_fallback=False,
        )
        assert event.options[0].effects == {"mood": 1, **({"relationships": expected} if expected else {})}
        assert event.options[1].effects == {"relationships": {"Leon": 3}}
        assert [o.text for o in event.options] == labels
        assert len(requests) == tracker.option_calls == 1

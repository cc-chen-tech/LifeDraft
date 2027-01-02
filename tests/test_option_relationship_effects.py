"""Keep a checked choice when just one relationship effect has no recipient."""

import json

import pytest

from config.feature_flags import set_feature
from src.ai.models import EventOption
from src.ai.option_generator import OptionGenerator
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
    menu.repair_relationship_effects(options)
    assert not menu.screen(options)
    assert all(extra in o.effects["relationships"] for o in options)


def test_cast_and_existing_story_evidence_remain_valid_when_a_sibling_delta_is_removed():
    menu = RoundOptionRecovery("林岚请陈平医生把收据递给周谨。", "zh", None, ["林岚", "陈平"])
    option = EventOption(
        text="当面归还收据", effects={"relationships": {"陈平": 1, "平医生": 4, "周谨": 2}}
    )
    menu.repair_relationship_effects([option])
    assert option.effects == {"relationships": {"陈平": 1, "周谨": 2}}
    assert menu.screen([option]) == [option]


def test_canonical_recipient_and_known_role_survive_the_same_repair():
    people = [{"name": "周谨", "role": "老同学"}]
    settings = {"relationships": {"key_people": people}}
    menu = RoundOptionRecovery("底片找到了。", "zh", settings, ["林岚", "周谨"])
    option = EventOption(text="把底片交还", effects={"relationships": {"老同学": 2, "摄影助理": 1}})
    OptionGenerator.normalize_option_relationships([option], settings)
    assert menu.repair_relationship_effects([option]) == 1
    assert option.effects == {"relationships": {"周谨": 2}}
    assert menu.repair_relationship_effects([option]) == 0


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

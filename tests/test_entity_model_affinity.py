"""Only the relationship ledger and explicit collection inputs may set affinity."""

import json

import pytest

from config.feature_flags import reset_features, set_feature
from src.ai.models import EventOption, GameEvent
from src.game.daily_timeline import build_daily_timeline
from src.game.game_loop import GameLoop
from src.game.round.daily_choice_processor import DailyChoiceProcessor
from src.game.state import PlayerState
from src.services.entity_recognition_materializer import materialize_recognized_entities
from src.services.entity_recognition_service import EntityRecognitionService, clear_entity_recognition_cache
from tests.story_provider import provider

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _settings():
    clear_entity_recognition_cache()
    set_feature("daily_enrichment_history", True)
    set_feature("daily_story_evidence", True)
    try:
        yield
    finally:
        clear_entity_recognition_cache()
        reset_features()


@pytest.mark.parametrize("number", ["90", "1e999"])
def test_first_day_model_cannot_override_a_choice_or_discard_other_updates(number):
    day = "2026-02-01"
    state = PlayerState(
        timeline_version=2, timeline=build_daily_timeline(start_date=day, day_index=0),
        relationships={"方梨": 60, "夏遥": 0},
    )
    event = GameEvent(
        event_id="first", story_date=day,
        event_description="裴安打开剧场大门。方梨答应帮忙。夏遥留在门外。",
        options=[EventOption(text="向方梨道谢", effects={"relationships": {"方梨": 3}}),
                 EventOption(text="进门", effects={})],
    )
    # The three concurrent requests can finish in any order.
    reply = json.dumps({
        "summary": "剧场开门了。",
        "fact_updates": [{"action": "new", "subject": "剧场", "fact": "已开门"}],
        "items": [], "landmarks": [],
        "characters": [
            {"name": name, "role": "同事", "description": "剧场职员", "affinity": "score"}
            for name in ("裴安", "方梨", "夏遥")
        ],
    }).replace('"score"', number)
    saved = []
    with provider(*[(reply, "stop")] * 3) as (gen, requests, _):
        loop = GameLoop(language="zh", ai_generator=gen)
        loop.player_state, loop.current_event = state, event
        loop._daily_postprocess_persist_callback = lambda: saved.append(state.to_dict()) or True
        try:
            DailyChoiceProcessor(
                player_state_getter=loop.get_state,
                current_event_getter=lambda: loop.current_event,
                current_event_setter=lambda value: setattr(loop, "current_event", value),
                postprocess_callback=loop._process_daily_record,
            ).make_choice(event_id=event.event_id, revision=1, option_index=0)
        finally:
            loop.shutdown()
    assert len(requests) == 3
    [snapshot] = saved
    [record] = snapshot["day_history"]
    assert record["postprocessing_status"] == "complete" and record["summary"] == "剧场开门了。"
    assert snapshot["established_facts"][0]["fact"] == "已开门"
    for name, expected in (("裴安", 50), ("方梨", 63), ("夏遥", 0)):
        assert snapshot["relationships"][name] == snapshot["characters"][name]["affinity"] == expected
        assert snapshot["characters"][name]["relationship_desc"] == "剧场职员"
    assert all("affinity" not in row for row in record["postprocessing"]["entities"]["characters"])
    json.dumps(snapshot, allow_nan=False)


@pytest.mark.parametrize("language,eligible", [("zh", None), ("en", None), ("zh", ["方梨"])])
def test_legacy_recognition_keeps_descriptive_fields_only(language, eligible):
    name, story = ("Mara", "Mara helps out.") if language == "en" else ("方梨", "方梨说，她来帮忙。")
    reply = json.dumps({
        "characters": [{"name": name, "role": "crew", "description": "stage hand", "affinity": 90}],
        "items": [], "landmarks": [],
    })
    with provider((reply, "stop")) as (gen, _, _):
        result = EntityRecognitionService(gen.ai_client).recognize_from_history(
            [{"week": 1, "round": 1, "event_description": story}], [], [], [],
            language=language, eligible_character_names=eligible,
        )
    [person] = result["characters"]
    assert person["role"] == "crew" and person["description"] == "stage hand"
    assert "affinity" not in person


@pytest.mark.parametrize("number", [float("inf"), float("-inf"), float("nan")])
def test_non_model_scores_still_work_and_non_finite_numbers_use_defaults(number):
    state = PlayerState(relationships={"夏遥": 0})
    materialize_recognized_entities(state, {
        "characters": [{"name": "方梨", "affinity": 73}, {"name": "裴安", "affinity": number},
                       {"name": "夏遥", "affinity": 90}],
        "landmarks": [{"name": "紫藤剧院", "appear_count": number}],
    })
    assert state.relationships == {"方梨": 73, "裴安": 50, "夏遥": 0}
    assert state.landmarks["紫藤剧院"]["appear_count"] == 1

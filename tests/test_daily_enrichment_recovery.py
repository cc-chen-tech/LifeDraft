"""Exercise extraction, persistence retries and delayed daily updates together."""

import json
from types import SimpleNamespace

import pytest

from src.ai.summary_generator import SummaryGenerator
from src.game.daily_timeline import build_daily_timeline
from src.game.game_loop import GameLoop
from src.game.state import PlayerState
from src.game.story_service import StoryService
from src.game.world_constraint_freshness import derive_legacy_freshness

pytestmark = [pytest.mark.unit]


def _loop(world_response, narrative_response='{"summary":"林舟推开了店门。"}'):
    state = PlayerState(
        player_name="林舟",
        timeline_version=2,
        timeline=build_daily_timeline(start_date="2026-08-13", day_index=1),
        day_history=[
            {
                "day_index": 0,
                "event_id": "shop",
                "event_description": "林舟在雨中走进书铺。",
                "choice": "查看账本",
                "postprocessing_status": "pending",
            }
        ],
    )
    loop = object.__new__(GameLoop)
    loop.player_state = state
    world_calls = []
    narrative_calls = []

    def respond(response, calls):
        def call(**kwargs):
            calls.append(kwargs)
            if isinstance(response, Exception):
                raise response
            return response

        return SummaryGenerator(SimpleNamespace(call=call))

    service = SimpleNamespace(
        compress_narrative=respond(narrative_response, narrative_calls).compress_narrative,
        extract_world_updates=respond(world_response, world_calls).extract_world_updates,
    )
    loop.story_service = StoryService(service, "zh")
    loop._recognize_daily_entities = lambda _: {"items": [{"name": "旧账本"}]}
    loop._daily_postprocess_persist_callback = lambda: True
    return loop, world_calls, narrative_calls


@pytest.mark.parametrize(
    "response",
    [
        TimeoutError("provider unavailable"),
        '{"error":"provider unavailable"}',
        '{"location_updates":null}',
        '{"habit_updates":[null]}',
        '{"fact_updates":[',
    ],
)
def test_failed_extraction_is_retryable_and_does_not_apply_partial_results(response):
    loop, calls, _ = _loop(response)
    persisted = []
    loop._daily_postprocess_persist_callback = (
        lambda: persisted.append(loop.player_state.to_dict()) or True
    )
    loop._process_daily_record("shop")
    state = loop.player_state
    record = state.day_history[0]
    assert record["postprocessing_status"] == "failed"
    assert "postprocessing" not in record
    assert "provider unavailable" not in record["postprocessing_error"]
    assert not state.items
    # A timed-out request has no content to revise. A later job may still recover the day.
    assert len(calls) == (1 if isinstance(response, TimeoutError) else 2)
    assert not derive_legacy_freshness(state.day_history).world_derivations_are_fresh

    recovered, retry_calls, _ = _loop('{"fact_updates":[]}')
    recovered.player_state = PlayerState.from_dict(persisted[0])
    recovered._queue_daily_postprocessing = recovered._process_daily_record
    recovered._retry_pending_daily_postprocessing()
    record = recovered.player_state.day_history[0]
    assert len(retry_calls) == 1
    assert record["postprocessing_status"] == "complete"
    assert "postprocessing_error" not in record
    assert len(record["postprocessing"]["world"]) == 7
    assert not any(record["postprocessing"]["world"].values())
    assert "旧账本" in recovered.player_state.items


@pytest.mark.parametrize("response", [TimeoutError(), "只有纯文本", '{"summary":"  "}'])
def test_narrative_fallback_cannot_mark_a_day_complete(response):
    loop, _, calls = _loop('{"fact_updates":[]}', response)
    loop._process_daily_record("shop")
    assert loop.player_state.day_history[0]["postprocessing_status"] == "failed"
    # A timed-out request has no content to revise. A later job may still recover the day.
    assert len(calls) == (1 if isinstance(response, TimeoutError) else 2)
    assert not loop.player_state.items


def test_retry_after_persistence_failure_does_not_duplicate_applied_updates():
    world = {"commitment_updates": [{"action": "new", "description": "下周还书"}]}
    loop, calls, summaries = _loop(json.dumps(world))
    loop._daily_postprocess_persist_callback = lambda: False
    loop._process_daily_record("shop")
    assert loop.player_state.day_history[0]["postprocessing_status"] == "failed"
    loop.player_state = PlayerState.from_dict(loop.player_state.to_dict())
    loop._daily_postprocess_persist_callback = lambda: True
    loop._process_daily_record("shop")
    assert loop.player_state.day_history[0]["postprocessing_status"] == "complete"
    assert len(loop.player_state.world_model_data["active_commitments"]) == 1
    assert len(calls) == len(summaries) == 1


def test_recovered_older_day_preserves_newer_location_and_keeps_its_own_history():
    def move(character, place):
        return {"action": "move", "character": character, "to": place}

    old = {"location_updates": [move("林舟", "书铺"), move("周芸", "车站")]}
    loop, _, _ = _loop(json.dumps(old))
    state = loop.player_state
    state.day_history.append(
        {
            "day_index": 1,
            "event_id": "home",
            "postprocessing_status": "complete",
            "postprocessing": {"world": {"location_updates": [move("林舟", "家中")]}},
        }
    )
    state.world_model_data["character_locations"] = {"林舟": {"location": "家中"}}
    loop._process_daily_record("shop")
    assert state.day_history[0]["postprocessing_status"] == "complete"
    assert (
        state.day_history[0]["postprocessing"]["world"]["location_updates"]
        == old["location_updates"]
    )
    assert state.world_model_data["character_locations"]["林舟"]["location"] == "家中"
    assert state.world_model_data["character_locations"]["周芸"]["location"] == "车站"


@pytest.mark.parametrize("affinity", [0, 87])
def test_recognizing_an_introduced_character_preserves_earned_affinity(affinity):
    loop, _, _ = _loop('{"fact_updates":[]}')
    state = loop.player_state
    state.relationships["沈明堂"] = affinity
    loop._recognize_daily_entities = lambda _: {"characters": [{"name": "沈明堂", "affinity": 35}]}
    loop._process_daily_record("shop")
    assert state.day_history[0]["postprocessing_status"] == "complete"
    assert state.get_character("沈明堂").affinity == state.relationships["沈明堂"] == affinity


def test_exception_in_late_world_update_leaves_no_partial_history():
    world = {
        "location_updates": [{"action": "move", "character": "林舟", "to": "车站"}],
        "career_updates": [{"action": "new", "character": ["林舟"], "new_role": "店长"}],
    }
    loop, _, _ = _loop(json.dumps(world))
    state = loop.player_state
    before = state.model_dump()["world_model_data"]
    loop._process_daily_record("shop")
    assert state.day_history[0]["postprocessing_status"] == "failed"
    assert state.world_model_data == before
    assert "postprocessing" not in state.day_history[0]


def test_older_day_keeps_distinct_facts_without_reopening_resolved_work():
    old = {
        "fact_updates": [
            {"action": "new", "subject": "林舟", "category": "role", "fact": "店主"},
            {"action": "new", "subject": "林舟", "category": "location", "fact": "书店"},
        ],
        "commitment_updates": [{"action": "new", "description": "下周归还账本"}],
        "habit_updates": [{"action": "new", "character": "林舟", "habit": "每晚记账"}],
        "causal_updates": [
            {"action": "new", "cause": "拿走旧账本", "expected_consequence": "遭追问"}
        ],
    }
    loop, _, _ = _loop(json.dumps(old))
    state = loop.player_state
    future = {"action": "new", "subject": "林舟", "category": "location", "fact": "家中"}
    state.established_facts = [future]
    state.day_history.append(
        {
            "day_index": 1,
            "event_id": "home",
            "postprocessing_status": "complete",
            "postprocessing": {
                "world": {
                    "fact_updates": [future],
                    "commitment_updates": [{"action": "fulfilled", "description": "归还账本"}],
                    "habit_updates": [{"action": "remove", "character": "林舟", "habit": "记账"}],
                    "causal_updates": [{"action": "resolved", "cause": "旧账本"}],
                }
            },
        }
    )
    loop._process_daily_record("shop")
    assert state.day_history[0]["postprocessing_status"] == "complete"
    assert {f["fact"] for f in state.established_facts} == {"店主", "家中"}
    assert not state.character_habits
    assert not state.world_model_data.get("active_commitments")
    assert not state.world_model_data.get("causal_chains")

"""Offline SDK contracts for automatic, chapter-scoped collection recognition."""

import json

import httpx
import pytest

from config.feature_flags import reset_features, set_feature
from src.game.daily_enrichment import apply_daily_enrichment, daily_extraction_state
from src.game.daily_timeline import build_daily_timeline
from src.game.game_loop import GameLoop
from src.game.state import PlayerState
from src.services.entity_recognition_service import (
    EntityRecognitionService,
    clear_entity_recognition_cache,
)
from tests.story_provider import provider

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolated_recognition():
    clear_entity_recognition_cache()
    set_feature("daily_enrichment_history", True)
    set_feature("daily_story_evidence", True)
    set_feature("truncation_recovery", True)
    try:
        yield
    finally:
        clear_entity_recognition_cache()
        reset_features()


def _day(index, story):
    return {
        "day_index": index, "event_id": f"chapter-{index}", "revision": 1,
        "event_description": story, "postprocessing_status": "pending",
    }


def _player(history):
    return PlayerState(
        timeline_version=2, player_name="何青", day_history=history,
        timeline=build_daily_timeline(start_date="2026-01-01", day_index=len(history)),
    )


def _reply(*, items=(), characters=(), landmarks=()):
    return json.dumps(
        {"items": items, "characters": characters, "landmarks": landmarks}, ensure_ascii=False,
    )


def test_long_daily_replay_only_pays_for_the_target_chapter_and_delivers_the_model_description():
    history = [_day(i, "过往码头的雨声。" * 130) for i in range(23)]
    history[4]["event_description"] = "顾珊说，她曾在灯塔值班。"
    story = "何青来了。顾珊说，她找到了旧唱片。"
    today = _day(23, story)
    today.update(choice="明天请谢风给唱片估价。", story_continuation="她把唱片带回了蓝鲸剧场。")
    state = _player([*history, today, _day(24, "后天才到的客人。")])
    view = daily_extraction_state(state, today)
    character = {"name": "顾珊", "description": "替剧场找回旧唱片的守灯人", "role": "守灯人"}
    reply = _reply(
        characters=[character, character, {"name": "何青", "description": "主角"},
                    {"name": "谢风", "description": "选项中才出现"}],
        landmarks=[{"name": "蓝鲸剧场", "description": "旧唱片的归宿"}],
    )
    with provider((reply, "stop")) as (gen, requests, events):
        loop = GameLoop(language="zh", ai_generator=gen)
        loop.player_state = state
        result = loop._recognize_daily_entities(view)
        assert loop._recognize_daily_entities(view) == result

    [(body, timeout)] = requests
    prompt = body["messages"][1]["content"]
    assert "过往码头" not in prompt and "后天" not in prompt and "谢风" not in prompt
    assert story in prompt and today["story_continuation"] in prompt
    assert len(prompt) < 1500 and body["max_tokens"] <= 2048 and 0 < timeout <= 90
    assert body["response_format"] == {"type": "json_object"}
    assert body["thinking"] == {"type": "disabled"}
    assert [event["finish_reason"] for event in events] == ["stop"]
    [person] = result["characters"]
    assert person["name"] == "顾珊" and person["description"] == character["description"]
    assert person["appear_count"] == 2
    assert person["appear_contexts"] == ["顾珊说，她找到了旧唱片。"]
    assert [row["name"] for row in result["landmarks"]] == ["蓝鲸剧场"]


def test_repeated_objects_use_all_prose_but_not_menu_summary_or_model_counts():
    history = [
        _day(0, "这里有蓝釉杯、银扣针和紫藤剧院。"),
        _day(1, "林岸说，明天见。"),
        _day(2, "林岸带来了蓝釉杯和银扣针。紫藤剧院门前多了黄瓷碗。"),
    ]
    history[1].update(summary="黄瓷碗。", choice="去找黄瓷碗。")
    reply = _reply(
        items=[{"name": name, "description": "一件旧物", "appear_count": 100}
               for name in ("蓝釉杯", "黄瓷碗", "银扣针")],
        characters=[{"name": "林岸", "description": "熟客"}],
        landmarks=[{"name": "紫藤剧院", "description": "年久失修"}],
    )
    with provider((reply, "stop"), (reply, "stop")) as (gen, requests, _):
        service = EntityRecognitionService(gen.ai_client)
        result = service.recognize_from_history(history, ["银扣针"], ["林岸"], [], min_appearances=2)
        assert [(r["name"], r["appear_count"]) for r in result["items"]] == [("蓝釉杯", 2)]
        assert result["characters"] == []
        assert result["landmarks"][0]["appear_count"] == 2
        history[0]["event_description"] = "这里有银扣针和紫藤剧院。"
        changed = service.recognize_from_history(history, ["银扣针"], ["林岸"], [], min_appearances=2)
        assert changed["items"] == []
    assert len(requests) == 2


def test_rare_longer_place_fragment_cannot_hide_a_recurring_landmark_on_day_30():
    history = [_day(0, "南风码头。"), *[_day(i, "雨声很近。") for i in range(1, 29)]]
    state = _player([*history, _day(29, "南风码头。走过南风码头。")])
    reply = _reply(landmarks=[{"name": "南风码头", "description": "旧渡口"}])
    with provider((reply, "stop")) as (gen, _, _):
        loop = GameLoop(language="zh", ai_generator=gen)
        loop.player_state = state
        result = loop._recognize_daily_entities(state)

    [place] = result["landmarks"]
    assert (place["name"], place["description"], place["appear_count"]) == ("南风码头", "旧渡口", 3)


@pytest.mark.parametrize("model_person", [True, False])
def test_excluded_item_name_cannot_displace_a_person_with_the_same_surname(model_person):
    history = [_day(0, "蓝釉杯。"), _day(1, "沈先生说，风筝的名字叫沈舟。桌上摆着旧蓝釉杯。")]
    reply = _reply(
        characters=[{"name": "沈先生", "description": "做风筝的人"}] if model_person else [],
        items=[{"name": "蓝釉杯", "description": "茶杯"}, {"name": "旧蓝釉杯", "description": "旧杯"}],
    )
    with provider((reply, "stop")) as (gen, _, _):
        result = EntityRecognitionService(gen.ai_client).recognize_from_history(
            history, ["沈舟"], [], [], min_appearances=2,
        )
    assert [r["name"] for r in result["characters"]] == ["沈先生"]
    assert [(r["name"], r["appear_count"]) for r in result["items"]] == [("蓝釉杯", 2)]


@pytest.mark.parametrize("number", ["90", "1e999"])
def test_model_extra_fields_cannot_set_affinity_or_break_other_daily_updates(number):
    state = _player([_day(0, "天晴了。"), _day(1, "裴悠扬在紫藤剧院摆好蓝釉杯。")])
    day = state.day_history[-1]
    reply = _reply(
        characters=[{"name": "裴悠扬", "description": "布置会场", "role": "场务",
                     "affinity": "model_value", "category": "other", "bonus": 20}],
        items=[{"name": "蓝釉杯", "description": "茶杯", "category": "keepsake",
                "importance": "important", "role": "不适用", "bonus": 10}],
        landmarks=[{"name": "紫藤剧院", "description": "演出场所", "category": "building",
                    "importance": "critical", "role": "不适用", "bonus": 30}],
    ).replace('"model_value"', number)
    with provider((reply, "stop")) as (gen, _, _):
        loop = GameLoop(language="zh", ai_generator=gen)
        loop.player_state = state
        entities = loop._recognize_daily_entities(state)
    apply_daily_enrichment(
        state, day, {"summary": "会场布置妥当。"},
        {"fact_updates": [{"action": "new", "subject": "剧院", "fact": "已经开门"}]}, entities,
    )
    assert day["summary"] == "会场布置妥当。" and state.established_facts[0]["fact"] == "已经开门"
    assert state.relationships["裴悠扬"] == state.characters["裴悠扬"]["affinity"] == 50
    assert state.characters["裴悠扬"]["role"] == "场务"
    assert state.items["蓝釉杯"]["importance"] == "important"
    assert state.landmarks["紫藤剧院"]["is_key_location"]
    common = {"name", "description", "importance", "appear_count", "appear_contexts"}
    for group, kind in (("characters", "role"), ("items", "category"), ("landmarks", "category")):
        [row] = day["postprocessing"]["entities"][group]
        assert set(row) <= common | {kind}


def test_story_text_aliases_count_until_explicitly_cleared_and_new_people_need_only_one_mention():
    history = [
        {"day_index": 0, "story_text": "展柜里有一盏风灯。"},
        {"day_index": 1, "story_text": "裴悠扬接过了风灯。"},
    ]
    reply = _reply(
        items=[{"name": "风灯", "description": "旧展品"}],
        characters=[{"name": "裴悠扬", "description": "新来的保管员"}],
    )
    with provider((reply, "stop"), (reply, "stop")) as (gen, requests, _):
        service = EntityRecognitionService(gen.ai_client)
        result = service.recognize_from_history(history, [], [], [], min_appearances=2)
        assert [r["name"] for r in result["characters"]] == ["裴悠扬"]
        assert [r["appear_count"] for r in result["items"]] == [2]
        history[0]["event_description"] = ""
        assert not service.recognize_from_history(history, [], [], [], min_appearances=2)["items"]
    assert len(requests) == 2


def test_one_oversized_chapter_keeps_the_input_limit_and_both_ends_of_the_story():
    today = "第一盏灯。" + "星" * 20000 + "最后一盏灯。"
    with provider((_reply(), "stop")) as (gen, requests, _):
        EntityRecognitionService(gen.ai_client).recognize_from_history(
            [_day(0, "旧章。"), _day(1, today)], [], [], [],
        )
    [(body, _)] = requests
    prompt = body["messages"][1]["content"]
    assert len(prompt) < 16000 and "第一盏灯" in prompt and "最后一盏灯" in prompt


@pytest.mark.parametrize("invalid", [
    ('{"items":[', "length"), (_reply(), "length"), ('{"items":[', "stop"),
    ('{"items":[]}', "stop"), httpx.Response(503, json={"error": {"message": "offline"}}),
    (_reply(characters=[{"name": "方梨", "role": [], "description": "船主"}]), "stop"),
    (_reply(items=[{"name": "钥匙", "category": None, "description": "开船舱"}]), "stop"),
])
def test_failed_extraction_has_its_own_receipt_without_losing_world_changes_or_poisoning_cache(invalid):
    state = _player([_day(0, "船到了。"), _day(1, "方梨递来钥匙。")])
    day = state.day_history[-1]
    reply = _reply(characters=[{"name": "方梨", "description": "船主"}])
    with provider(invalid, (reply, "stop")) as (gen, requests, _):
        loop = GameLoop(language="zh", ai_generator=gen)
        loop.player_state = state
        failed = loop._recognize_daily_entities(state)
        assert len(requests) == 1
        recovered = loop._recognize_daily_entities(state)
        assert len(requests) == 2 and recovered["characters"][0]["description"] == "船主"
        apply_daily_enrichment(
            state, day, {"summary": "船已靠岸。"},
            {"fact_updates": [{"action": "new", "subject": "船", "fact": "已靠岸"}]}, failed,
        )
        assert day["postprocessing"]["entities"]["extraction_failed"] is True
        assert day["summary"] == "船已靠岸。" and state.established_facts[0]["fact"] == "已靠岸"
        assert set(state.characters) == {"方梨"} and set(state.items) == {"钥匙"}
        assert state.characters["方梨"]["relationship_desc"] != "船主"


def test_failed_day_30_uses_the_same_history_threshold_and_never_trusts_part_of_a_bad_response():
    history = [_day(0, "南风码头。地图。"), *[_day(i, "雨声很近。") for i in range(1, 29)]]
    state = _player([*history, _day(29, "南风码头。走过南风码头。方梨递来钥匙。地图。")])
    incomplete = '{"items":[{"name":"地图","description":"无效描述"}],"characters":[]}'
    with provider((incomplete, "stop")) as (gen, requests, _):
        loop = GameLoop(language="zh", ai_generator=gen)
        loop.player_state = state
        result = loop._recognize_daily_entities(state)
    assert len(requests) == 1 and result["extraction_failed"] is True
    assert [(p["name"], p["appear_count"]) for p in result["landmarks"]] == [("南风码头", 3)]
    assert [(i["name"], i["appear_count"]) for i in result["items"]] == [("地图", 2)]
    assert result["items"][0]["description"] != "无效描述"
    assert [c["name"] for c in result["characters"]] == ["方梨"]


def test_failed_chapter_keeps_local_entities_after_save_and_next_day_without_replaying_the_world():
    # Three concurrent SDK calls can arrive in any order. Only the entity schema is missing.
    second = json.dumps({
        "summary": "方梨递来钥匙。",
        "fact_updates": [{"action": "new", "subject": "船舱", "fact": "已有钥匙"}],
    })
    third = json.dumps({"summary": "雨停了。", "fact_updates": [], **json.loads(_reply())})
    responses = [(second, "stop")] * 3 + [(third, "stop")] * 3
    saved = []
    with provider(*responses) as (gen, requests, _):
        loop = GameLoop(language="zh", ai_generator=gen)
        loop.player_state = _player([_day(0, "船到了。"), _day(1, "方梨递来钥匙。")])
        loop.player_state.day_history[0]["postprocessing_status"] = "complete"

        def save():
            saved.append(json.dumps(loop.player_state.to_dict(), allow_nan=False))
            return True

        loop._daily_postprocess_persist_callback = save
        try:
            loop._process_daily_record("chapter-1")
            loop.player_state = PlayerState.from_dict(json.loads(saved[-1]))
            loop._process_daily_record("chapter-1")
            loop.player_state.day_history.append(_day(2, "雨停了。"))
            loop.player_state.timeline = build_daily_timeline(start_date="2026-01-01", day_index=3)
            loop._process_daily_record("chapter-2")
        finally:
            loop.shutdown()
    assert len(saved) == 2 and len(requests) == 6
    assert sum(body["max_tokens"] == 2048 for body, _ in requests) == 2
    for snapshot in saved:
        state = PlayerState.from_dict(json.loads(snapshot))
        day = state.day_history[1]
        assert day["postprocessing_status"] == "complete" and day["summary"] == "方梨递来钥匙。"
        receipt = day["postprocessing"]
        assert receipt["entities"]["extraction_failed"] is True
        assert receipt["entities_materialized"]["added_items"] == ["钥匙"]
        assert receipt["entities_materialized"]["added_characters"] == ["方梨"]
        assert set(state.characters) == {"方梨"} and set(state.items) == {"钥匙"}
        assert [fact["fact"] for fact in state.established_facts] == ["已有钥匙"]
    assert state.day_history[2]["postprocessing"]["entities"] == json.loads(_reply())


@pytest.mark.parametrize("path", ["weekly", "manual", "en", "first", "history_off", "evidence_off"])
def test_non_incremental_paths_keep_the_original_history_and_recovery_policy(path):
    history = [_day(0, "第一段正文。"), _day(1, "第二段正文。")]
    if path == "weekly":
        for row in history:
            row.pop("day_index")
    if path == "first":
        history = history[:1]
    if path == "history_off":
        set_feature("daily_enrichment_history", False)
    if path == "evidence_off":
        set_feature("daily_story_evidence", False)
    with provider(('{"items":[', "length"), ('],"characters":[],"landmarks":[]}', "stop")) as (
        gen, requests, _,
    ):
        EntityRecognitionService(gen.ai_client).recognize_from_history(
            history, [], [], [], language="en" if path == "en" else "zh",
            eligible_character_names=[] if path == "manual" else None,
        )
    assert [body["max_tokens"] for body, _ in requests] == [2048, 3072]
    assert "第一段正文" in requests[0][0]["messages"][1]["content"]

"""Reject anachronisms in historical stories without discarding ordinary prose."""

import json

import pytest

from src.ai.harness.era_validator import validate_era_consistency
from src.ai.harness.quality_level import QualityLevel
from src.ai.quick_validator import quick_validate_story
from src.ai.story_generator import StoryGenerator
from src.game.daily_timeline import build_daily_timeline
from tests.story_provider import provider

pytestmark = pytest.mark.unit

_SETTINGS = {"name": "于谦", "era": {"era_description": "明永乐十九年"}}
_ERA = {"era_type": "ancient", "era": "明永乐十九年"}
_CAMERA = "他拿出相机拍了一张。"


@pytest.mark.parametrize(
    "prose,term,violation",
    [
        ("大人嘱咐于谦相机行事。", "相机", _CAMERA),
        ("静候号令，相机而动。", "相机", "案上摆着一台照相机。"),
        ("兵部令守将相机处置。", "相机", "于谦用数码相机拍照。"),
        ("他打算相机进言。", "相机", _CAMERA),
        ("且容他相机应变。", "相机", _CAMERA),
        ("且相机而行，相机而作。", "相机", _CAMERA),
        ("相机办理，事后再报。", "相机", _CAMERA),
        ("当相机行事，切记相机行事。", "相机", "他把相机收起来。"),
        ("愿君百事顺遂。", "百事", "他喝了百事可乐。"),
        ("家和百事兴。", "百事", "百事的瓶盖还在。"),
        ("他想起了京东路的旧事。", "京东", "他在京东下单。"),
        ("那批粮草来自京东东路。", "京东", "他打开京东。"),
        ("京东西路送来急报。", "京东", "京东的包裹送到了。"),
        ("老者问他，汝可知乎？", "知乎", "他打开了知乎。"),
        ("先生笑道，尔知乎？", "知乎", "他在知乎提问。"),
        ("屋外雨声滴滴，帐中灯火未熄。", "滴滴", "他用滴滴打车。"),
        ("檐前雨滴滴，门外马嘶。", "滴滴", "他在滴滴叫车。"),
        ("他推着平板车走出城门。", "平板", "她用平板电脑。"),
        ("The latter was heavier.", "latte", "He ordered a latte."),
        ("She put down a silver platter.", "latte", "She drank two lattes."),
        ("Her steps clattered on the stairs.", "latte", "He paid for a latte."),
        ("He flattened the paper.", "latte", "He ordered a latte."),
        ("A little flattery worked.", "latte", "She ordered a latte."),
        ("The slatted shutters opened.", "latte", "He ordered a latte."),
        ("The letter read SEALED.", "LED", "An LED lamp flickered."),
        ("They carved NOT TO BE KILLED.", "LED", "An OLED screen lit up."),
        ("The inscription read MISLED.", "LED", "He held a QLED panel."),
    ],
)
def test_historical_meanings_do_not_mask_an_actual_device_or_brand(prose, term, violation):
    language = "en" if prose.isascii() else "zh"

    def quick(text):
        return quick_validate_story(text, character_settings=_SETTINGS, language=language)

    assert validate_era_consistency(prose, _ERA)[0]
    assert quick(prose).passed
    for text in (violation, prose + violation, violation + prose, prose[:-1] + "，" + violation):
        passed, _, info = validate_era_consistency(text, _ERA)
        assert not passed and term in info["found_modern"]
        assert any(f.code == "ERA_MISMATCH" for f in quick(text).hard_findings)


@pytest.mark.parametrize(
    "text",
    [
        "于谦见案头有一台相机。",
        "给照相机办理托运。",
        "为相机办理保修手续。",
        "他给相机办理了退货。",
        "相机办理托运时要取出电池。",
        "相机应变焦了。",
        "他订购了京东路由器。",
        "他听见滴滴打车的提示音。",
        "百事可乐摆在桌上。",
        "那辆平板车里有一台平板。",
        "他浏览知乎。",
        "他在知乎上写了相机行事的典故。",
        "他在相机旁写下相机行事四字。",
        "她在木桌上放下了一杯latte。",
        "Her latte's foam settled.",
        "LED灯亮了。",
        "He switched on the LEDs.",
        "She connected a miniLED panel.",
        "An AMOLED screen glowed.",
    ],
)
def test_modern_objects_still_fail_in_historical_prose(text):
    assert not validate_era_consistency(text, _ERA)[0]


_OPENING = (
    "于谦立志守卫边城，眼下却连入营的腰牌也没有。\n\n"
    "清晨，城头鼓响。于谦展开一封急信，上头只有四个字，相机行事。"
)
_OPTIONS = {"options": [
    {"text": "进言守将", "effects": {"mood": 1}, "likely_choice": True},
    {"text": "回府准备", "effects": {"energy": -1}},
    {"text": "修书上报", "effects": {"knowledge": 1}},
]}


def test_master_opening_can_deliver_the_first_in_range_idiom_after_two_overshoots(monkeypatch):
    monkeypatch.setenv("ENABLE_CONSTRAINT_HARNESS", "true")
    monkeypatch.setenv("ENABLE_SOFT_NARRATIVE_LENGTHS", "true")
    oversized = "大雨落在城墙上。" * 300
    draft = _OPENING + "见城中粮草将尽，他该先见守将，还是赶去粮仓？"
    chunks = []
    with provider(*[(text, "stop") for text in (oversized, oversized, draft, json.dumps(_OPTIONS))]) as (gen, requests, _):
        gen.story_gen = StoryGenerator(gen.ai_client, QualityLevel.MASTER)
        event = gen.generate_round_event(
            player_state={
                "game_id": 31, "week": 0, "current_round": 0, "player_name": "于谦",
                "life_vision": "守卫边城", "timeline_version": 2,
                "timeline": build_daily_timeline(start_date="1421-04-15", day_index=0),
            },
            character_settings=_SETTINGS, language="zh", round_number=0, round_context="",
            stream_callback=chunks.append,
        )
    assert event.delivery_notice is None
    assert len(requests) == 4 and len(event.options) == 3
    assert event.event_description == draft
    assert chunks == [draft]


def test_only_actual_era_violation_gets_a_repair_location():
    draft = _OPENING + "草料还未送到营门。" * 22 + _CAMERA + "守军正在换班。" * 30
    result = quick_validate_story(draft, character_settings=_SETTINGS)
    assert not result.passed
    start, end, code = result.repair_spans[0]
    assert code == "ERA_MISMATCH"
    assert draft.index(_CAMERA) <= start < end <= draft.index(_CAMERA) + len(_CAMERA)

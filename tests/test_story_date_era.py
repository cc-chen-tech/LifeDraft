"""Story dates must outrank incidental historical words in a character dossier."""

import copy
from unittest.mock import MagicMock

import pytest

from config.prompts._helpers import _build_era_anachronism_constraints
from src.ai.harness.era_validator import validate_era_consistency
from src.ai.harness.quality_level import QualityLevel
from src.ai.quick_validator import QuickValidator, quick_validate_story
from src.ai.story_generator import StoryGenerator

pytestmark = pytest.mark.unit

PHONE = "江蓝拿出手机，给周志强看了一眼铺租明细。"


def _bookshop():
    return {
        "name": "江蓝",
        "era": {"year": 2026, "era_description": "江南小镇的夏天"},
        "world": {"world_description": "老街上有明朝留下的石桥。"},
        "relationships": {"key_people": [{"name": "周志强", "hometown": "洛阳"}]},
    }


def test_daily_retry_keeps_the_phone_and_uses_one_story_call():
    settings = _bookshop()
    before = copy.deepcopy(settings)
    client = MagicMock()
    draft = PHONE + "江蓝把租约铺开，周志强指着其中一行，等她看清才接着讲。" * 38
    client.call.return_value = draft
    options = MagicMock()
    options.generate_options_only.return_value = MagicMock(options=[MagicMock(text="核对条款")])
    state = {
        "player_name": "江蓝", "week": 0, "current_round": 0,
        "timeline": {"version": 2, "day_index": 2, "day_number": 3, "current_date": "2026-08-15"},
        "day_history": [{
            "day_index": 1, "choice": "明早先找周志强当面谈条件，再应付姐姐",
            "event_description": "姐姐约江蓝第二天去她家。", "effects_applied": {},
        }],
        "resume_view": {"phase": "generating", "previous_failure": {
            "code": "RETRY_EXHAUSTED", "summary": "故事生成未能完成",
            "detail": "详情：检测到现代元素: 手机",
        }},
    }

    StoryGenerator(client, quality_level=QualityLevel.EXPERT).generate_round_event(
        player_state=state, language="zh", round_number=0, round_context="",
        character_settings=settings, option_generator=options,
    )

    assert client.call.call_count == 1
    assert options.generate_options_only.call_args.kwargs["story_description"] == draft
    assert settings == before


@pytest.mark.parametrize("language", ["zh", "en"])
def test_story_prompt_and_validator_agree_despite_old_bridge_and_hometown(language):
    settings = _bookshop()
    prompt = _build_era_anachronism_constraints(settings, language)
    assert ("反向时代漂移" if language == "zh" else "REVERSE ERA DRIFT") in prompt
    assert QuickValidator.extract_era_context(settings)["era_type"] == "modern"
    assert quick_validate_story(PHONE, character_settings=settings).passed
    assert not quick_validate_story("郎君在西市付了三百文铜钱。", character_settings=settings).passed


def test_canonical_origin_beats_stale_dynasty_projection():
    settings = {
        "story_origin": {
            "start_date": "2026-08-13", "starting_age": 28,
            "era_description": "江南小镇的夏天", "life_stage_description": "准备开书店",
            "world_context": "独立书店生意清淡",
        },
        "era": {"year": 960, "era_description": "北宋"},
    }
    context = QuickValidator.extract_era_context(settings)
    assert context["era"] == "江南小镇的夏天"
    assert context["era_type"] == "modern"
    assert validate_era_consistency(PHONE, context)[0]


@pytest.mark.parametrize("era", [
    {"year": "2026", "era_description": "古代建筑保护区"},
    {"era_description": "2027年，清代老宅改成了书店"},
    {"era_description": "2026年夏天", "world_context": "宋代瓷器展"},
])
def test_contemporary_year_beats_incidental_dynasty(era):
    context = QuickValidator.extract_era_context({"era": era})
    assert context["era_type"] == "modern"
    assert validate_era_consistency(PHONE, context)[0]


@pytest.mark.parametrize("label", ["周志强的家乡", "明早去江南", "清晨的老街", "每月三千元", "架空琉璃纪元", "周末赶集", "开店前两周"])
def test_isolated_characters_in_undated_prose_are_not_dynasties(label):
    assert validate_era_consistency(PHONE, {"era": label})[0]


@pytest.mark.parametrize("label", ["周", "唐", "明永乐十九年", "大清康熙年间", "北宋", "唐代长安"])
def test_dynasties_and_regnal_dates_still_reject_phones(label):
    assert not validate_era_consistency(PHONE, {"era": label})[0]


def test_historical_year_is_not_replaced_by_modern_biography():
    settings = {"era": {"year": 742, "era_description": "河畔小镇"}, "traits": "喜欢现代文学"}
    assert not quick_validate_story(PHONE, character_settings=settings).passed
    assert "手机" in _build_era_anachronism_constraints(settings, "zh")


def test_explicit_cyberpunk_remains_distinct():
    settings = {"era": {"year": 2077, "era_description": "原创赛博朋克都市"}}
    context = QuickValidator.extract_era_context(settings)
    assert context["era_type"] == "cyberpunk"
    assert validate_era_consistency("她调试神经接口。", context)[0]
    assert not validate_era_consistency("她走进夜之城。", context)[0]


@pytest.mark.parametrize("label, year, expected", [
    ("唐朝书生穿越到现代", 2026, "modern"),
    ("现代学生穿越回唐朝", 742, "ancient"),
    ("唐朝书生穿越到现代", None, "modern"),
    ("从现代穿越回到唐代", None, "ancient"),
])
def test_time_travel_uses_the_scene_not_the_departure(label, year, expected):
    settings = {"era": {"era_description": label, "year": year}}
    context = QuickValidator.extract_era_context(settings)
    assert context["era_type"] == expected
    assert validate_era_consistency(PHONE, context)[0] == (expected == "modern")
    prompt = _build_era_anachronism_constraints(settings, "zh")
    assert ("手机" in prompt) == (expected == "ancient")


@pytest.mark.parametrize("label", [
    "明清时期", "秦汉时期", "两晋时期", "隋唐", "两宋之交", "唐宋", "清中叶",
])
def test_undated_compound_era_labels_still_reject_devices(label):
    settings = {"era": {"era_description": label}, "relationships": {"key_people": []}}
    result = quick_validate_story(PHONE, character_settings=settings)
    assert not result.passed
    assert "检测到现代元素: 手机" in result.issues

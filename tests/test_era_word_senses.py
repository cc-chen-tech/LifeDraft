"""A substring with a different meaning must not disguise a real era violation."""

import pytest

from src.ai.harness.era_validator import validate_era_consistency
from src.ai.quick_validator import quick_validate_story

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "era,prose,term,drift",
    [
        ("现代", "铁锈屑落在掌心里，像一撮碾碎的旧铜钱。", "铜钱", "他付了两枚铜钱。"),
        ("现代", "水面上的月亮像一枚铜钱。", "铜钱", "她付了铜钱。"),
        ("现代", "石头上有块铜钱大小的锈斑。", "铜钱", "他收下铜钱。"),
        ("现代", "她在窗台上养了一盆铜钱草。", "铜钱", "她从钱袋中掏出铜钱。"),
        ("现代", "队长安慰了她。", "长安", "她策马进了长安。"),
        ("唐朝", "檐下的雨滴滴答答地响。", "滴滴", "他打开滴滴打车。"),
        ("唐朝", "雨水一滴滴落在青石板上。", "滴滴", "她从滴滴叫了辆车。"),
        ("唐朝", "他弯腰拿铁锤。", "拿铁", "他喝了杯拿铁。"),
        ("唐朝", "她回去拿铁锹。", "拿铁", "她喝完了拿铁。"),
        ("唐朝", "那人身手机敏。", "手机", "她从袖中掏出手机。"),
    ],
)
def test_era_checks_use_only_the_local_meaning_of_each_match(era, prose, term, drift):
    context = {"era": era, "era_type": "modern" if era == "现代" else "ancient"}
    settings = {"era": {"era_description": era}}
    assert validate_era_consistency(prose, context)[0]
    assert quick_validate_story(prose, character_settings=settings, language="zh").passed
    for both in (prose + drift, drift + prose, prose.rstrip("。") + "，" + drift):
        passed, evidence, _ = validate_era_consistency(both, context)
        assert not passed and term in evidence
        quick = quick_validate_story(both, character_settings=settings, language="zh")
        assert any(f.code == "ERA_MISMATCH" for f in quick.hard_findings)


@pytest.mark.parametrize(
    "story",
    [
        "她像往常一样付了两枚铜钱。",
        "他付了几枚铜钱草草离开。",
        "他收下铜钱草率地记了一笔。",
        "那块饼只值一枚铜钱。",
        "他用那两枚铜钱买了菜。",
        "那像一枚铜钱就能买到的东西。",
    ],
)
def test_an_actual_historical_term_still_fails_in_a_modern_setting(story):
    assert not validate_era_consistency(story, {"era_type": "modern"})[0]


def test_a_comparison_does_not_whitelist_other_violations_in_the_same_draft():
    prose = "铁锈屑落在掌心里，像一撮碾碎的旧铜钱。周师傅把工具箱往地上一放，走到木柜前。"
    result = quick_validate_story(
        prose,
        language="zh",
        character_settings={"name": "林岚", "era": {"era_description": "现代"}},
        available_people=["林岚"],
    )
    assert [finding.code for finding in result.hard_findings] == ["HIGH_CONFIDENCE_UNKNOWN_PERSON"]
    passed, _, info = validate_era_consistency(prose + "他官拜将作监。", {"era_type": "modern"})
    assert not passed and info["found_historical"] == ["将作监"]
    assert not validate_era_consistency(prose + "她接入神经接口。", {"era_type": "modern"})[0]


@pytest.mark.parametrize("story", [
    "校长安排学生去春游。她进了长安。",
    "她在北京长安街等车。她连夜赶到长安。",
    "他负责广东市场。他要去东市。",
    "公司开拓陕西市场。她赶往西市。",
    "新娘子接过捧花。他唤她娘子。",
    "他好像一枚铜钱都没有。",
    "他开的价钱好像一枚铜钱。",
    "铜钱草旁边放着两串铜钱。",
    "林岚望向长安城外的渡口。",
])
def test_mentions_and_possessions_warn_but_only_period_payment_requires_an_edit(story):
    settings = {"era": {"era_description": "现代"}}
    quick = quick_validate_story(story, character_settings=settings)
    assert quick.passed and "ambiguous_era_term" in quick.warnings
    for combined in (story + "她付了两枚铜钱。", "她付了两枚铜钱。" + story):
        result = quick_validate_story(combined, character_settings=settings)
        assert [f.code for f in result.hard_findings] == ["ERA_MISMATCH"]
        assert result.repair_spans == [(combined.index("付了") + 4, combined.index("付了") + 6, "ERA_MISMATCH")]

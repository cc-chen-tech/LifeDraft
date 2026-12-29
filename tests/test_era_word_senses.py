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
        ("现代", "校长安排学生去春游。", "长安", "她进了长安。"),
        ("现代", "她在北京长安街等车。", "长安", "她连夜赶到长安。"),
        ("现代", "他负责广东市场。", "东市", "他要去东市。"),
        ("现代", "公司开拓陕西市场。", "西市", "她赶往西市。"),
        ("现代", "新娘子接过捧花。", "娘子", "他唤她娘子。"),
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
        "他好像一枚铜钱都没有。",
        "他开的价钱好像一枚铜钱。",
        "他付了几枚铜钱草草离开。",
        "他收下铜钱草率地记了一笔。",
        "那块饼只值一枚铜钱。",
        "他用那两枚铜钱买了菜。",
        "那像一枚铜钱就能买到的东西。",
        "铜钱草旁边放着两串铜钱。",
        "林岚望向长安城外的渡口。",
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


@pytest.mark.parametrize(
    "context,masked,term,kind",
    [
        ({"era": "明永乐十九年"}, "檐下的水滴滴落在石阶上。", "滴滴", "ancient"),
        ({"era": "现代"}, "她在北京长安街等车。", "长安", "modern"),
        ({"era_type": "modern"}, "月亮像一枚铜钱。", "铜钱", "modern"),
        ({"era": "Medieval England"}, "她拿铁锤。", "拿铁", "ancient"),
        ({"era": "Medieval England"}, "İstanbul. Latte, ", "latte", "ancient"),
    ],
)
def test_era_occurrences_skip_only_masked_positions(context, masked, term, kind):
    from src.ai.harness.era_validator import EraOccurrence, era_occurrences

    first = "🌧️ " + masked
    last = first + term + "，" + masked
    text = last + term + "。"
    hits = era_occurrences(text, context)
    assert iter(hits) is hits
    assert list(hits) == [
        EraOccurrence(term, len(prefix), len(prefix) + len(term), kind)
        for prefix in (first, last)
    ]


def test_era_occurrences_preserve_overlap_without_changing_diagnostic_order():
    from dataclasses import FrozenInstanceError

    from src.ai.harness.era_validator import era_occurrences, locate_era_rejection

    text = "滴滴滴扫码支付短视频手机电脑"
    context = {"era_type": "ancient"}
    passed, message, details = validate_era_consistency(text, context)
    assert not passed
    assert message == "检测到现代元素: 手机, 电脑, 滴滴, 视频, 短视频"
    assert details["found_modern"] == [
        "手机", "电脑", "滴滴", "视频", "短视频", "扫码", "扫码支付"
    ]
    assert locate_era_rejection(text, message) == ("手机", text.index("手机"))
    hits = list(era_occurrences(text, context))
    assert [(hit.term, hit.start, hit.end) for hit in hits] == [
        ("滴滴", 0, 2),
        ("滴滴", 1, 3),
        ("扫码", 3, 5),
        ("扫码支付", 3, 7),
        ("短视频", 7, 10),
        ("视频", 8, 10),
        ("手机", 10, 12),
        ("电脑", 12, 14),
    ]
    with pytest.raises(FrozenInstanceError):
        hits[0].start = 9


def test_era_occurrences_do_not_decide_which_use_is_a_brand():
    from src.ai.harness.era_validator import era_occurrences

    text = "廊下重归安静，只剩檐角滴水，一滴滴敲在石阶上。他打开滴滴叫车。"
    context = {"era": "明永乐十九年"}
    hits = list(era_occurrences(text, context))
    assert [(h.term, h.start) for h in hits] == [("滴滴", 15), ("滴滴", text.rindex("滴滴"))]
    assert not validate_era_consistency(text, context)[0]


@pytest.mark.parametrize(
    "context,text,accepted",
    [
        ({}, "手机", True),
        ({"era_type": "ancient"}, "A smartphone and an Espresso.", True),
        ({"era_type": "modern"}, "她来到了 Night City。", False),
        ({"era": "现代"}, "他付了两枚铜钱，连接神经接口。", False),
        ({"era": "现代"}, "她从长安去了 ARASAKA。", False),
        ({"era": "古代"}, "他用手机联系荒坂集团。", False),
        ({"era": "赛博朋克", "era_type": "ancient"}, "他打开手机。", True),
        ({"era_type": "cyberpunk"}, "He arrived in NIGHT CITY.", False),
    ],
)
def test_era_occurrences_exclude_other_domains(context, text, accepted):
    from src.ai.harness.era_validator import era_occurrences

    assert list(era_occurrences(text, context)) == []
    assert validate_era_consistency(text, context)[0] is accepted

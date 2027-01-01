"""Quick and harness checks must agree on explicit Chinese speech attribution."""

import pytest

from src.ai.harness.validators import validate_third_person
from src.ai.quick_validator import QuickValidator

pytestmark = pytest.mark.unit

CAST = ["周芸", "陈澄"]


@pytest.mark.parametrize(
    "story",
    [
        "周芸说，我想等你回来。",
        "陈澄在梦里对自己说，我要回去。",
        "她轻声说：我想等你回来。",
        "周芸在信里写道，我想等你回来。",
        "信上写着：我想等你回来。",
        "信里写道：我想等你回来。",
        "他在门口说，我想回家。",
        "她在车站说，我想等他。",
        "他在电话那头说，我想明天回家。",
        "周芸在车站候车时低声说，我想等你回来。",
        "周芸说：“我想等你回来。我要你平安。”",
        "她读到这里：『我想问你，「我应该回去吗？」』",
        '陈澄拿起纸条，上面写着："我想回去。我会等你。"',
    ],
)
def test_attributed_dialogue_or_letter_is_not_narration(story):
    assert QuickValidator().validate(story, available_people=CAST).passed
    assert validate_third_person(story, {"available_people": CAST})[0]


@pytest.mark.parametrize(
    "story",
    [
        "我想等你回来。",
        "我在信里写道，我想等你回来。",
        "我对她说，我想等你回来。",
        "有人说，我想等你回来。",
        "陌生人说，我想等你回来。",
        "她说：“票已经买好了。”我走进屋。",
        '陈澄说："票买了。"我走进屋。',
        "信上写着：我想等你回来。我走进屋。",
        "周芸说，我想等你回来；我走进屋。",
        "周芸说，我想等你回来！我走进屋。",
        "周芸说，我想等你回来\n我走进屋。",
        "周芸说，我想等你回来\r我走进屋。",
        "周芸说：\n我走进屋。",
        "她说：“我想等你回来。",
        "“她走了。\n我走进屋。”",
        "周芸没有说，我想等你回来。",
        "她在家里没有说，我走了。",
        "她在电话那头没说，我想明天回家。",
        "他在院里听人说，我想到了别的办法。",
        "她在屋里等我说，我想回家。",
        "周芸说，我不回了……我走进屋。",
        "周芸说，我不回了\u2028我走进屋。",
    ],
)
def test_unattributed_or_subsequent_narration_remains_visible(story):
    result = QuickValidator().validate(story, available_people=CAST)
    assert any("第一人称" in issue for issue in result.issues)
    assert not validate_third_person(story, {"available_people": CAST})[0]


def test_cast_attribution_requires_a_known_whole_name():
    story = "周芸说，我想等你回来。"
    for cast in (None, ["周.*"], ["芸"], ["陈澄"]):
        result = QuickValidator().validate(story, available_people=cast)
        assert any("第一人称" in issue for issue in result.issues)
        assert not validate_third_person(story, {"available_people": cast})[0]


# The SDK returned this unquoted caption on both its first and second attempts.
_CAPTION = (
    "何柳把卡递过来，字迹歪歪斜斜，只有两行。"
    "周栖低头看，上面写着：我在这条江上焊了三十年船。"
    "这张照片里，是我刚放下焊枪的样子。"
)
_CODE = "POSSIBLE_FIRST_PERSON_QUOTATION"


@pytest.mark.parametrize("caption,cast", [
    (_CAPTION, ["周栖", "何柳"]),
    ("他展开油画。题签上写着：我离开乡下很久了。这幅油画里，是我儿时见过的景色。", []),
    ("他转过玻璃板，背面有一行铅笔字： 我想把照片留给妹妹。", []),
    ("她打开旧相册。末页的署名下只有一句话:我想把照片留给妹妹。", CAST),
])
def test_isolated_unquoted_excerpt_is_advisory_with_independent_narration(caption, cast):
    story = "她停在展柜前。墙上的照片又换了一批。" + caption + "她把照片留在原地，推门出去。"
    result = QuickValidator().validate(story, available_people=cast)
    assert result.passed
    finding, = [item for item in result.findings if item.code == _CODE]
    assert finding.severity.value == "warning" and finding.confidence < 0.5
    assert finding.message == _CODE and not finding.evidence
    assert validate_third_person(story, {"available_people": cast})[0]


def test_independent_narration_can_begin_in_a_subordinate_clause():
    story = "走廊很暗，周栖把相册翻过来。旁边的几张照片已经发黄。" + _CAPTION.split("。", 1)[1] + "她把卡片收好。"
    result = QuickValidator().validate(story, available_people=["周栖"])
    assert result.passed and _CODE in result.warnings


@pytest.mark.parametrize("excerpt", [
    "我在这条江上焊了三十年船。",
    "她读到这里，\n我走出门口。",
    "她低头看，上面写着：\n我走出门口。",
    "她低头看，上面写着：我想出去。我走出门口。",
    "她低头看，上面写着：我想出去。纸条上另有一句：我推开门。",
    "她低头看，上面写着：“我想出去。",
    "她低头看，上面写着：我走出门口。”",
    "两个人各忙各的：我在炉边生火，她在灶前洗菜。",
    "屋里只有两个人：我和她。",
    "她低头看，上面写着：我想出去。\n——我推开房门。",
    "事情可以概括成一句话：我修船，她管账。",
    "旁白：我在这里住过三年。",
    "她低头看，上面写着：我想出去。\n——我走出门口。",
    "她低头看，上面写着：我想出去。随后我走出门口。",
    "她低头看，上面写着：我想出去。她并不知道，是我藏起的。",
    "她低头看，上面写着：我想出去。小赵这才想起，是我送她的那封信。",
    "她低头看，上面写着：我想出去。她指着这张照片说，是我藏起来的。",
    "她低头看，上面写着：我想出去。她在相册里，是我放进去的。",
    "她低头看，上面写着：我想出去。这张旧票上，是我画的记号。",
    "她低头看，上面写着：我想出去。她把相册收起。门口，是我遗失的行李。",
    "她低头看，上面写着：我想出去。\n门口，是我遗失的行李。",
    "她低头看，上面写着：我想出去。照片里，是我小时候的样子。随后我推开房门。",
    "她低头看，上面写着：我想出去'。",
    "她低头看，上面写着：我想出去。她没能拦住我，过了一会我走出大门。",
    "“那就这样。”：我推开门。",
])
def test_sparse_but_direct_or_repeated_narration_remains_blocking(excerpt):
    story = "她翻开一张旧照片。窗外雨还在下。" + excerpt + "她把照片收了起来。"
    result = QuickValidator().validate(story)
    assert not result.passed
    assert any(item.code == "FIRST_PERSON_NARRATION" and item.severity.value == "hard" for item in result.findings)


def test_caption_does_not_veto_an_expert_chapter_or_consume_another_attempt():
    import json

    from tests.story_round_transport import round_settings, round_transport

    story = (
        "她推开窗，走到柜台边，把客人送来的底片一张一张码好。"
        + "".join(f"第{i}张是轮船靠岸的下午，船舷边的人背对着镜头。" for i in range(1, 24))
        + _CAPTION
        + "她把照片按在窗玻璃上，船名清清楚楚。"
        + "".join(f"她翻到第{i}页，旧日的造船厂和船坞在相纸上慢慢显了出来。" for i in range(24, 47))
        + "她把底片装进了信封。"
    )
    assert 1200 <= len(story) <= 1400
    options = json.dumps({"options": [
        {"text": text, "effects": {"mood": 1}, "likely_choice": index == 0}
        for index, text in enumerate(["把底片交给船厂", "联系当年的船长", "把照片挂在橱窗里"])
    ]}, ensure_ascii=False)
    with round_settings(), round_transport(story, '{"issues":[],"should_retry":false}', options) as session:
        generate, args, tracker, calls, chunks = session
        event = generate(**args)
    assert event.event_description == story == "".join(chunks)
    assert [option.text for option in event.options] == ["把底片交给船厂", "联系当年的船长", "把照片挂在橱窗里"]
    assert tracker.prose_calls == tracker.option_calls == 1
    assert len(calls) == tracker.total_calls == 3


@pytest.mark.parametrize("other", [
    "随后我推开房门。", "于是我跑回家。", "接着我抬起头。", "转眼间我摘下帽子。",
])
@pytest.mark.parametrize("position", ["before", "next", "after", "paragraph"])
def test_caption_does_not_explain_an_independent_narrator(other, position):
    lead = "她翻开一张旧照片。窗外雨还在下。"
    caption = "她低头看，上面写着：我想出去。"
    close = "她把照片收了起来。"
    story = {
        "before": other + lead + caption + close,
        "next": lead + caption + other + close,
        "after": lead + caption + close + other,
        "paragraph": lead + caption + "\n" + other + close,
    }[position]
    result = QuickValidator().validate(story)
    assert not result.passed
    assert any(item.code == "FIRST_PERSON_NARRATION" for item in result.findings)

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

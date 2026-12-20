"""An explicit UI instruction in a cached story is never playable prose."""

import pytest

from src.ai.story_cache import contains_interface_instruction

pytestmark = [pytest.mark.unit]


@pytest.mark.parametrize("story", [
    "城外传来一阵马蹄声。点击存档。",
    "请点击“读档”按钮继续。",
    "点击结束回合。",
    "城外传来一阵马蹄声，请点击存档按钮继续游戏。",
    "请点击下方的‘结束回合’按钮。",
    "请点击存档以保存进度。",
    "请点击存档\n城楼上传来脚步声。",
    "The gate fell shut. Click End Turn to continue.",
    "Tap the ‘Save’ button.",
    'Select "Load Game".',
    'Click End Turn\nThe gate opened.',
])
def test_cache_identifies_an_explicit_interface_instruction(story):
    assert contains_interface_instruction(story)


@pytest.mark.parametrize("story", [
    "驿站的公文已经存档，守军接到新的任务。",
    "他在办公室点击存档目录，找到了旧合同。",
    "他指着下方的存档按钮，想起过去的游戏。",
    "屏幕上是存档按钮的草稿，请点击存档目录寻找原件。",
    "选择存档的日期是她的工作。",
    "A click echoed as he took his turn to load the cart.",
    "She turned to save the player from the falling beam.",
    "Press the latch to restart the engine.",
])
def test_cache_preserves_ordinary_narrative_uses(story):
    assert not contains_interface_instruction(story)

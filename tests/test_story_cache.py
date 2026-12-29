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


@pytest.mark.parametrize("text", [
    "点击\n结束本回合！", "Click\nEnd Turn!",
    "按下存档键", "点击结束本回合", "Click Save", "点击存档", "点击存档按钮", "请按下“读档”按钮。", "点击结束回合", "按下保存游戏按钮",
    "点击『存档』按钮", "点击《存档》按钮", "请点击 存档 按钮", "点击 “存档” 按钮",
    "点击存档按钮，以保存进度", "点击结束回合；", "Click End Turn;", "Click on End Turn",
    "Click on the Save button", "Click on “End Turn”", "Press the Load Game button to continue the game.",
    "Click on “ End Turn ” to continue.", "Click the Next Turn button.",
    "Choose End Turn", "Click the End Turn icon", "Click the Save button to continue playing",
    "选择下一回合", "选择存档以保存进度", 'Tap the "Save" button.', "Click End Turn to continue.",
    "Tap Save Game", "Select Load Game.", "Please press the “Load” button.",
])
def test_interface_option_requires_a_whole_command(text):
    from src.ai.story_cache import is_interface_option

    assert is_interface_option(text)


@pytest.mark.parametrize("text", [
    "Click\nEnd Turn!\nShe read those words.", "“点击\n结束本回合！”",
    "她说，点击 存档 按钮", "请“点击存档”", "“点击『存档』按钮”", "点击『存档』按钮？",
    "按下老相机上的“存档”按钮", "点击《存档》按钮保全录音", "点击『存档》按钮", "点击“存档按钮",
    "“Click on End Turn”", "Please “click Save”", "Click on End Turn?", "Click on End Turn; she read it.",
    "Click on the Save button on the recorder", "Click on “Save' button", "Select ‘Load’",
    "“点击存档按钮”", "把纸条上的「点击存档按钮」读给他听", "他说，点击存档按钮。", "按下电梯按钮",
    "按下录音机上的存档按钮", "点击存档按钮保存手稿", "选择存档", "选择下一回合的对手",
    "点击存档按钮？", "拒绝点击存档按钮", "不点击存档按钮", "先合上书。点击存档按钮。",
    '"Click Save"', "Read “Click the Save button” aloud", "She said, click Save.",
    "Press the elevator button", "Press the Save button on the recorder", "Select Load",
    "Click the Save button?", "Refuse to click Save", "Choose who takes the next turn",
])
def test_ambiguous_or_narrated_option_is_not_an_interface_command(text):
    from src.ai.story_cache import is_interface_option

    assert not is_interface_option(text)


@pytest.mark.parametrize("text", ["按下存档键", "点击结束本回合"])
def test_option_only_labels_do_not_change_cache_search(text):
    assert not contains_interface_instruction(text)

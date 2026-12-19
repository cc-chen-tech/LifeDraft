"""Physical predicates and nearby objects must identify a *specific* ambiguous word."""

import pytest

from src.ai.quick_validator import QuickValidator, quick_validate_story

pytestmark = pytest.mark.unit


def _hits(text):
    return QuickValidator()._check_forbidden_words(text, "en")


@pytest.mark.parametrize(
    "scene",
    [
        "She set her tool roll on the platform and began with the level. "
        "She put down the brass level, its bubble resting a hair from center.",
        "The bubble on the level was still a hair's breadth from center.",
        "Mara set the level along the iron rail, watched the bubble wobble, and made a mark.",
        "She laid the level across the sill and examined the gap.",
        "Set the level on the workbench.",
        "She put the level down on the table.",
        "He rested his level against the beam.",
        "She crouched to level the head against the floor's slope.",
        "She knelt to level the camera.",
        "Level the tripod before opening the case.",
        "He tried to level the platform.",
        "She held the spirit level. Mara lowered the level and looked out through the window.",
        "The person holding the level carried a level and a notebook. "
        '"I only report what the level tells me."',
        "Mara saw a borrowed level and a notebook. The level showed a slight tilt.",
        "The wheel's seized. You'll want to turn it before you trust the glass.",
        "He needed to turn it again.",
        "They tried to turn it carefully.",
        '"I’ve watched this thing turn. It used to be smooth," he said.',
        "He watched that old machine turn.",
        "She could not stop watching the tug turn its nose toward the channel.",
        "They saw the ferry turn its bow to port.",
        "The ship began to turn its stern toward the pier.",
        "She let out a breath and started back down the turn, her boots finding the treads.",
        "He went up the turn of the stairs.",
        "It might save you a broken rib.",
        "It would save her a broken arm.",
        "That could save us a trip.",
        "It will save them the trouble of coming back.",
        "This might save me some time.",
        '“The council knows who has been in this building.” She sighed. “I’m trying to save it.”',
        "They meant to tear down the old library. We were trying to save it.",
        "The roof was in danger. They fought to save it.",
        "A sound from the stairwell made her turn.",
        "The sudden noise made him turn.",
        "Footsteps behind them made them turn around.",
        "A knock at the door made her turn toward the stairs.",
    ],
)
def test_physical_meaning_does_not_spill_into_adjacent_controls(scene):
    assert not _hits(scene)
    assert quick_validate_story(scene, language="en").passed
    for label in ("Click Save.", "End the turn.", "Select Level."):
        assert len(_hits(f"{scene} {label}")) == 1
        assert len(_hits(f"{label} {scene}")) == 1


@pytest.mark.parametrize(
    "control",
    [
        "She began with the level on hard.",
        "He lowered the level to easy.",
        "The level tells me to start again.",
        "She set the level to hard.",
        "She set the level on the menu.",
        "She put the level on the screen.",
        "He set the level at 3.",
        "The bonus bubble on the level earned her an extra move.",
        "The bubble on the level was worth three points.",
        "She unlocked the level.",
        "He completed the level.",
        "Load the level.",
        "Level the character.",
        "Level up the camera.",
        "He spent the turn watching the boat.",
        "On her turn it fell over.",
        "On the next turn its nose lit up.",
        "On his turn he rolled the dice.",
        "He spent a turn going down the steps.",
        "She wanted a turn before dinner.",
        "You won't save your progress.",
        "Save to a new slot.",
        "Save you a bonus.",
        "She was trying to save it.",
        "She entered the building and opened a file. She tried to save it.",
        "The library is safe. Save it.",
        "She saw the building. She tried to save it and quit.",
        "She made her turn.",
        "A sound marked her turn.",
        "The noise made her turn end.",
        "A sound made her turn and she rolled the dice.",
        "He made his turn on the stairs.",
        "He tried to spend his turn before the bell.",
        "They watched a bonus turn.",
        "They watched the extra turn.",
        "The guards went down the stairs. They spent the turn on a bonus.",
        "She started the turn near the stairs.",
    ],
)
def test_owning_a_tool_is_not_enough_to_silence_another_word(control):
    prefix = "She held a spirit level. They watched the wheel turn. "
    assert _hits(control)
    assert _hits(prefix + control) == _hits(control)


@pytest.mark.parametrize(
    "label",
    [
        "Start with the level",
        "Set the level on the workbench",
        "Put the level down",
        "Lower the level",
        "Level the tripod",
        "Watch this thing turn",
        "Turn its nose to port",
        "You need to turn it again",
        "Save you a broken rib",
        "Save them a trip",
    ],
)
@pytest.mark.parametrize("lead", ["Click ", "Select the button marked “", "Tap "])
def test_explicit_controls_beat_physical_predicates(lead, label):
    text = lead + label + ("”" if lead.endswith("“") else "") + "."
    assert len(_hits(text)) == 1, text


@pytest.mark.parametrize(
    "speech",
    [
        '"Your turn," the woman said. "Since it\'s your key that got us this far."',
        '“Your turn,” she said. “Because you have the key.”',
        '“Your turn,” the old man whispered, “since you hold the rope.”',
        "'Your turn,' he said. 'Because you hold the lantern.'",
        '"Your turn," Mara said. "Since it is your hammer."',
        '"Your turn." The worker murmured. "Because you have the map."',
    ],
)
def test_dialogue_can_put_a_speaker_between_an_offer_and_its_physical_reason(speech):
    assert not _hits(speech)
    for prefix in ("Click ", "Press the button labeled ", "Choose "):
        assert len(_hits(prefix + speech)) == 1
    assert len(_hits(speech + " End your turn.")) == 1


@pytest.mark.parametrize(
    "line",
    [
        '"Your turn," the woman said.',
        '"Your turn," she said. "Because you have a bonus."',
        '"Your turn," she said. "Since you hold the key to the next round."',
        '"Your turn," she said. "Since you hold the key, now roll the dice."',
        '"Your turn," she said. "Because you have the key that gives four points."',
        '"Your turn," the screen said. "Because you have the key."',
        '"Your turn," the woman said. "Because you have the key.\n',
        '“Your turn," the woman said. “Since you have the key.”',
        '“Your turn,” the woman said. "Since you have the key."',
        '"Your turn," she said. The worker replied. "Since you have the key."',
        '"Your turn," she said. "Since you have a bonus card."',
        '"Your turn," the woman said. "Since you have the key." Roll the dice.',
    ],
)
def test_unrelated_or_playable_dialogue_still_mentions_a_turn(line):
    assert _hits(line)


@pytest.mark.parametrize("text", ["She began with the level.", "He lowered the level.", "The level tells me."])
def test_unqualified_level_reference_stays_ambiguous(text):
    assert len(_hits(text)) == 1


@pytest.mark.parametrize("object_name", ["photo", "map", "spreadsheet", "file", "drawing", "bookmark", "email", "note"])
@pytest.mark.parametrize("verb", ["tried", "was trying"])
def test_a_more_recent_object_supersedes_the_building(object_name, verb):
    text = f"The building needed repairs. She opened the {object_name}. She {verb} to save it."
    assert len(_hits(text)) == 1


@pytest.mark.parametrize(
    "text",
    [
        '"Your turn," Screen said. "Since you hold the key."',
        '"Your turn," she said. "Because you hold the key that opens the menu."',
        '"Your turn," she said. "Because you have the map that ends the match."',
        '"Your turn," she said. "Because you have the map that opens the next stage."',
        '"Your turn," she said. "Because you have the key that wins the game."',
    ],
)
def test_control_or_play_evidence_in_the_same_utterance_wins(text):
    assert any("'turn'" in issue for issue in _hits(text))

"""Common expressions in prose still need separate checks for game instructions."""

import pytest

from src.ai.quick_validator import QuickValidator, quick_validate_story

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "sentence",
    [
        "A turn of phrase gave him away.",
        "She remembered that odd turn of phrase.",
        "There was a turn in the weather.",
        "They waited for the tide to turn.",
        "The crew waited for a turn in the weather.",
        "They were waiting for the wind to turn.",
        "It was time for the tide to turn.",
        "They watched the tide turn.",
        "They watched the wind turn.",
        "Would it turn again?",
        "Would the wheel turn again?",
        "Could the engine ever turn over?",
        "At the hairpin turn, the path began to narrow.",
        "Her father slowed at a hairpin turn.",
        "He did her a good turn.",
        "They had done the widow a good turn.",
        "They wanted to do him a good turn.",
        "Turn down the radio, please.",
        "Turn the radio down.",
        "First turn off the engine.",
        "Turn on the pump.",
        "Turn up the volume.",
        "Turn the lights off on your way out.",
        "He was the last to turn eighteen.",
        "Her brother was about to turn twenty-one.",
        "She would turn 18 next month.",
        "She will turn ten next month.",
        "He might turn 20 next year.",
        "Mara would turn 30 in June.",
        "They were about to turn 21 tomorrow.",
        "He will turn 21 in September.",
        "They turn 12 tomorrow.",
        "When she turned back, he was about to turn 40.",
        "It took a week to save a little money.",
        "They hoped to save some time.",
        "She needed to save more water.",
        "She leaned down to save the old photograph.",
        "He managed to save the family photographs from the flood.",
        "The clockwork system was failing.",
        "The system of pulleys jammed.",
        "The system of gears was covered in dust.",
        "The pumping system had gone quiet.",
        "The power system failed at noon.",
        "The pulley system still worked.",
        "They installed a new cooling system.",
        "The load on the roof was too heavy.",
        "The load on the beam eased.",
        "The bubble in the level stayed in the center.",
        "The bubble inside his level floated to one side.",
        "She kept the camera level.",
        "The school held its first soccer game.",
        "He watched a game of basketball.",
        "It was a baseball game.",
    ],
)
def test_ordinary_expressions_do_not_hide_an_adjacent_command(sentence):
    validator = QuickValidator()
    assert quick_validate_story(sentence, language="en").passed
    for command in ("End your turn.", "Click Save.", "Open the system menu."):
        expected = validator._check_forbidden_words(command, "en")
        assert len(expected) == 1
        assert validator._check_forbidden_words(f"{sentence} {command}", "en") == expected
        assert validator._check_forbidden_words(f"{command} {sentence}", "en") == expected


@pytest.mark.parametrize(
    "text",
    [
        "He spent a good turn.",
        "Choose She Is About to Turn 18.",
        "It was the last to turn 5.",
        "The camera level-up button flashed.",
        "Wait for your next turn in the weather.",
        "Wait for your turn to turn off the pump.",
        "A bonus turn of phrase.",
        "Go To Turn 18 Tomorrow.",
        "Turn 12 tomorrow.",
        "The last to turn 12.",
        "Click Wait for a Turn in the Weather.",
        "She lost a turn in the weather.",
        "Skip a turn of phrase.",
        "She rolled the dice on the hairpin turn.",
        "They lost an extra hairpin turn.",
        "Wait for your turn again.",
        "Would it turn 12?",
        "Turn 18 is over.",
        "Go to turn 18 next month.",
        "They returned to turn 21 in September.",
        "You will start turn 21 tomorrow.",
        "She will turn 18 next month and roll the dice.",
        "He spent turn eighteen.",
        "Wait until turn eighteen.",
        "The tide was low. It was her turn.",
        "The engine was running. Finish your turn.",
        "The keeper showed him a photograph. Click Save.",
        "Save a little progress.",
        "Save the old file.",
        "Load on the next screen.",
        "She held the camera. The level was over.",
        "The system of rewards was clear.",
        "The school held a party. Start a new game.",
        "She hit the restart button on the computer.",
    ],
)
def test_nearby_real_objects_cannot_license_game_text(text):
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize("prefix", ["Click ", "Select the button marked ", "Tap the icon labeled “"])
@pytest.mark.parametrize(
    "label",
    [
        "Turn of Phrase",
        "A Turn in the Weather",
        "Hairpin Turn",
        "Wait for the Tide to Turn",
        "Watch the Tide Turn",
        "Would the Wheel Turn Again",
        "Do Her a Good Turn",
        "Turn Down the Radio",
        "Turn the Radio Down",
        "Turn 18 Next Month",
        "She Will Turn 18 Tomorrow",
        "He Was the Last to Turn Eighteen",
        "Save a Little Money",
        "Power System",
        "System of Gears",
        "Load on the Roof",
        "Bubble in the Level",
        "Camera Level",
        "Soccer Game",
    ],
)
def test_explicit_ui_labels_win_over_the_same_expression(prefix, label):
    text = prefix + label + ("”" if "“" in prefix else "") + "."
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "sentence",
    [
        "She used a sharp turn of phrase to silence him.",
        "He used a sudden turn in the weather to escape.",
        "She used that unexpected turn of phrase twice.",
        "He used his turn of phrase to amuse them.",
        "She used a hairpin turn to shake the tail.",
        "A click sounded. She used a clever turn of phrase.",
        "With a push he opened the gate and used a sudden turn in the weather to escape.",
        "He had a gift for an unusual turn of phrase.",
        "With a sharp turn of phrase, she defused the tension.",
        "He ignored the sign marked “Click Here”. A sudden turn in the weather brought rain.",
    ],
)
def test_independently_identified_idioms_can_be_used_in_prose(sentence):
    assert quick_validate_story(sentence, language="en").passed


@pytest.mark.parametrize("prefix", ["Click ", "Select ", "Tap the button marked ", "Press Next "])
@pytest.mark.parametrize(
    "label",
    [
        "Sharp Turn of Phrase",
        "Unexpected Turn of Phrase",
        "Very Unusual Turn of Phrase",
        "Sudden Turn in the Weather",
        "A Sharp Turn of Phrase",
        "Use a Sharp Turn of Phrase",
        "Use a Sudden Turn in the Weather",
        "Wait for a Turn in the Weather",
    ],
)
def test_modifier_or_use_verb_in_a_label_does_not_hide_a_command(prefix, label):
    assert QuickValidator()._check_forbidden_words(prefix + label + ".", "en")


@pytest.mark.parametrize(
    "text",
    [
        "She spent a sharp turn of phrase.",
        "She used her bonus turn in the weather.",
        "He used the rest of the turn in the weather.",
        "She used a sudden turn in the weather and won the match.",
        "They used their turn in the stairwell.",
        "He used a turn to roll the dice.",
        "She used a bonus turn of phrase.",
        "He lost his next turn in the weather.",
    ],
)
def test_use_can_still_govern_a_game_turn(text):
    assert QuickValidator()._check_forbidden_words(text, "en")


@pytest.mark.parametrize("prefix", ["Click ", "Select ", "Tap the button marked ", "Press Next "])
@pytest.mark.parametrize(
    "label",
    [
        "Use the Bubble in the Level",
        "Inspect the Bubble Inside His Level",
        "Keep the Camera Level",
        "Hold Your Camera Level",
        "Keep Your Head Level",
        "Use the System of Gears",
        "Check the Power System",
        "Repair the Pumping System",
        "Measure the Load on the Beam",
        "Watch the Soccer Game",
        "Play a Game of Tennis",
        "Find the Cricket Player",
        "Start the Chess Game",
        "You Can Use the System of Gears",
        "Can You Keep the Camera Level",
    ],
)
def test_unquoted_control_includes_the_action_before_a_physical_object(prefix, label):
    assert len(QuickValidator()._check_forbidden_words(prefix + label + ".", "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "Use the bubble in the level.",
        "She planned to use the system of gears.",
        "With a click she could keep the camera level.",
        "After a click he could check the power system.",
        "Press the lever to keep the camera level.",
        "He heard a click from the power system.",
        "With a soft tap he could use the system of gears.",
        "Click the button marked Continue. Keep the camera level.",
        "She read the label “Click Here” and checked the power system.",
        "They played a game of tennis.",
        "A tap on the shoulder reminded her to keep her head level.",
    ],
)
def test_the_same_actions_in_prose_are_not_interface_commands(text):
    assert quick_validate_story(text, language="en").passed


@pytest.mark.parametrize("place", ["stairs", "staircase", "path", "road", "trail"])
@pytest.mark.parametrize(
    "text",
    [
        "At the first turn of the {place}, she saw two men playing chess.",
        "At the second turn of the {place}, he saw a child moving a pawn.",
        "Playing a card, he pointed to the first turn in the {place}.",
        "Two men played chess at the third turn of the {place}.",
    ],
)
def test_explicit_bend_and_independent_tabletop_action(place, text):
    scene = text.format(place=place)
    assert quick_validate_story(scene, language="en").passed
    for control in ("End the turn.", "Click At the First Turn of the Stairs."):
        assert len(QuickValidator()._check_forbidden_words(scene + " " + control, "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "He moved a pawn on the first turn.",
        "She played chess. On the first turn she moved a pawn.",
        "Skip the first turn of the stairs.",
        "He spent the second turn of the road playing chess.",
        "They climbed the stairs. He played a card on the first turn.",
        "He moved a pawn at the second turn of the road and rolled the dice.",
        "They played chess. Click At the First Turn of the Stairs.",
    ],
)
def test_bends_cannot_negate_turn_costs_controls_or_gameplay(text):
    assert QuickValidator()._check_forbidden_words(text, "en")

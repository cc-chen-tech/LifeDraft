"""Keep literal actions and nearby game or interface instructions distinct."""

import pytest

from src.ai.quick_validator import QuickValidator, quick_validate_story

pytestmark = pytest.mark.unit


def hits(text):
    return QuickValidator()._check_forbidden_words(text, "en")


@pytest.mark.parametrize(
    "story",
    [
        '"Turn what?" she asked, following his gesture.\n\n"The wheel."',
        '“Turn what?” he asked. “The brass crank,” she said.',
        '"Turn what?" the old man asked, pointing at the door. "The key."',
        '"Turn what?" Mara whispered. "The iron lever."',
        "How does it turn at all?",
        "Can the wheel turn at all?",
        "What would it cost to make it turn freely again?",
        "He made the rotor turn slowly.",
        "She let the mechanism turn smoothly.",
        "The light made the dust between them turn slow and gold.",
        "The sun made the clouds turn pink.",
        "They saw the sky turn red.",
        "She climbed faster, and the fifth turn opened onto a narrow gallery.",
        "The second turn led to the landing.",
        "The third turn opened into a corridor.",
        "The door gave on the second turn, and the smell was unmistakable.",
        "The lock clicked on the third turn.",
        "The mechanism answered with a slow grinding turn.",
        "The wheel gave a slow turn.",
        "He tipped his king over with one finger, conceding the game, and stood.",
        "She knocked over her king and conceded the game.",
        "She held a spirit level. The level said otherwise.",
        "The level's bubble drifted, then settled, still a hair off.",
        "The brass level’s bubble moved to the center.",
        "She looked at the level one more time. The bubble held.",
        "She glanced at the level again. Its bubble settled.",
        '“Are you the one who left the level in the shed?” “The level was my father’s.”',
        "He kept his level in the toolbox.",
        'She set the level on the sill. “So you brought a level to prove it.” '
        '“I brought a level because I wanted to be sure.”',
    ],
)
def test_narrative_context_is_specific_to_one_occurrence(story):
    assert not hits(story)
    assert quick_validate_story(story, language="en").passed
    for action in ("Click End Turn.", "Select Level.", "Pause the game.", "Press Save."):
        assert len(hits(story + " " + action)) == 1
        assert len(hits(action + " " + story)) == 1


@pytest.mark.parametrize(
    "action",
    [
        '"Turn what?" she asked. "The next card."',
        '"Turn what?" she asked. The wheel jammed.',
        '"Turn what?" she asked, rolling the dice. "The wheel."',
        '"Turn what?" she asked. "The wheel of bonus points."',
        '“Turn what?" she asked. “The wheel.”',
        '"Turn what?" she said. Someone pointed. "The wheel."',
        'The dialog read "Turn what?" she asked. "The wheel."',
        "On the next turn it starts moving.",
        "She had no turn at all.",
        "Take a turn freely.",
        "Do not spend a turn slowly.",
        "He ended his turn and the lock clicked.",
        "The player took a turn at the door.",
        "On the second turn he opened the door.",
        "The door gave on the second turn and he rolled the dice.",
        "The next turn opened up a bonus.",
        "She spent the second turn going to the gallery.",
        "The second turn led to the scoreboard.",
        "She unlocked a grinding turn.",
        "He rolled the dice and conceded the game.",
        "He tipped the king over and paused the game.",
        "He conceded the game.",
        "The game was over.",
        "The level said otherwise.",
        "She chose a level to prove it.",
        "She left the level in the menu.",
        "The level was my father's.",
        "The level's bubble gave her five points.",
        "The level's bubble drifted and she earned a bonus.",
        "She checked the level again. The bubble awarded a bonus.",
        "She saw a level and selected the difficulty.",
        "She held a spirit level. She opened the menu. The level said otherwise.",
        "He set the level on the sill. She unlocked the level.",
        "She had a spirit level. She changed the settings and brought a level to the menu.",
        "She held a spirit level. The level was over. The level said otherwise.",
    ],
)
def test_an_ambiguous_mention_or_different_action_does_not_clear_a_warning(action):
    assert hits(action)
    assert not quick_validate_story(action, language="en").passed


@pytest.mark.parametrize("prefix", ["Click", "Tap the button marked", "She clicked the button labeled"])
@pytest.mark.parametrize(
    "label",
    [
        '“Turn what?” she asked. “The wheel.”',
        "Can the wheel turn at all?",
        "Make it turn freely",
        "The second turn opened onto a narrow gallery",
        "The door gave on the second turn",
        "The wheel gave a slow turn",
        "The level’s bubble drifted",
        "Look at the level again. The bubble held.",
        "Leave the level in the shed",
        "Bring a level to prove it",
        "The level said otherwise",
        "Concede the game",
    ],
)
def test_new_physical_predicates_inside_control_labels_are_still_checked(prefix, label):
    text = f"She held a spirit level. {prefix} {label}."
    assert len(hits(text)) == 1


@pytest.mark.parametrize("direction", ["twice to the left", "once to the right", "three times to port", "twice clockwise"])
def test_counted_rotations_still_require_a_verb(direction):
    sentence = f"Turn it {direction}."
    assert not hits(sentence)
    assert hits(f"On your turn it {direction} lit up.")
    assert hits("Click " + sentence)
    assert hits("It began to turn on its axis. Click " + sentence)


@pytest.mark.parametrize(
    "label",
    [
        "The level’s bubble moved on the screen.",
        "He checked the level again. Its bubble drifted across the menu.",
        "She left the level in the shed on the map screen.",
        "She looked at the level. The bubble drifted and awarded her five points.",
        "She rolled the dice. The door gave on the second turn.",
        "He played a card. The second turn opened onto a balcony.",
        "She moved a pawn. The first turn led to the landing.",
        "The lock clicked on the second turn and he played a card.",
        "The level’s bubble drifted across the difficulty selector.",
        '“Turn what?” she asked. “The wheel. Then roll the dice.”',
        '“Turn what?” she asked. “The wheel, then select the next option.”',
        "The wheel gave a slow turn on the bonus screen.",
        "He tipped his king over and conceded the game on the screen.",
        "He made the rotor turn slowly on the control panel.",
    ],
)
def test_a_physical_predicate_still_needs_local_non_game_context(label):
    assert hits(label)


@pytest.mark.parametrize(
    "scene",
    [
        "He played the level in the shed. The level was his father's.",
        "She completed the level in the workshop. The level was her mother's.",
        "He reached the level in the shed. The level was his father's.",
        "He chose “Set the level on the sill”. She brought a level to prove it.",
        "Select Set the level on the sill. She brought a level to prove it.",
        "She clicked “Leave the level in the shed.” The level was her mother's.",
        "She opened the level editor. He left the level in the shed on the screen.",
    ],
)
def test_a_control_cannot_establish_a_tool_for_a_later_reference(scene):
    assert len(hits(scene)) == 2


@pytest.mark.parametrize("context", ["He rolled the dice.", "She moved a pawn.", "She played a card."])
def test_prior_game_does_not_make_every_later_action_a_turn(context):
    assert not hits(context + " She walked out to the shed. The lock clicked on the second turn.")
    assert not hits(context + " He tried the lock. The door gave on the second turn.")
    assert not hits(context + " She climbed the stairs. The fifth turn opened onto a landing.")

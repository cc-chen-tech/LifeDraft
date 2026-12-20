"""Physical predicates and nearby objects must identify a *specific* ambiguous word."""

import pytest

from src.ai.quick_validator import quick_validate_story

from tests.compare_story_signals import advisory_words, assert_disposition, control_words, signal_words

pytestmark = pytest.mark.unit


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
    assert not control_words(scene)
    assert quick_validate_story(scene, language="en").passed
    for label in ("Click Save.", "End the turn.", "Select Level."):
        assert len(control_words(f"{scene} {label}")) == 1
        assert len(control_words(f"{label} {scene}")) == 1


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
    assert signal_words(control)
    assert signal_words(prefix + control) == signal_words(prefix) + signal_words(control)
    assert control_words(prefix + control) == control_words(control)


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
    assert len(signal_words(text)) == 1, text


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
    assert not control_words(speech)
    for prefix in ("Click ", "Press the button labeled ", "Choose "):
        assert len(control_words(prefix + speech)) == 1
    assert len(control_words(speech + " End your turn.")) == 1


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
    assert advisory_words(line)


@pytest.mark.parametrize("text", ["She began with the level.", "He lowered the level.", "The level tells me."])
def test_unqualified_level_reference_stays_ambiguous(text):
    assert len(advisory_words(text)) == 1


@pytest.mark.parametrize("object_name", ["photo", "map", "spreadsheet", "file", "drawing", "bookmark", "email", "note"])
@pytest.mark.parametrize("verb", ["tried", "was trying"])
def test_a_more_recent_object_supersedes_the_building(object_name, verb):
    text = f"The building needed repairs. She opened the {object_name}. She {verb} to save it."
    assert len(advisory_words(text)) == 1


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
    assert any("'turn'" in issue for issue in advisory_words(text))


@pytest.mark.parametrize(
    "speech",
    [
        '"Your turn, since you hold the key that turns the lock."',
        '"Your turn," she said. "Since you hold the key that turns the lock."',
        '"Your turn, since it is the key which turns in the lock."',
        '"Your turn," he said. "Because you hold the wheel that turns the gear."',
        '"Your turn," he said. "Because you have the key." She opened the door. He rolled the dice.',
    ],
)
def test_a_relative_verb_or_later_unrelated_move_does_not_make_a_game(speech):
    assert quick_validate_story(speech, language="en").passed
    assert not control_words(speech)


@pytest.mark.parametrize(
    "action",
    [
        "Now roll the dice.",
        "She rolled the dice.",
        "Then, roll a die.",
        "Please claim the bonus.",
        "Next, draw three cards.",
        "Mara moved a pawn.",
        "He used a bonus.",
        "She then rolled the dice and won the match.",
    ],
)
def test_next_action_can_identify_game_dialogue_despite_a_subject_or_step(action):
    phrase = '"Your turn," she said. "Because you have the key." '
    text = phrase + action
    assert_disposition(text, edit=False)
    assert len(advisory_words(text)) == 1


@pytest.mark.parametrize(
    "reason",
    [
        "earns two extra turns", "awards free turns", "costs two turns", "loses a turn", "ends a match",
    ],
)
def test_turn_as_a_noun_in_the_handoff_reason_still_counts(reason):
    assert advisory_words(f'"Your turn," she said. "Since you hold the key that {reason}."')


@pytest.mark.parametrize(
    "scene",
    [
        "She held a spirit level. She opened the difficulty selector. She lowered the level and closed the menu.",
        "She held a spirit level. She lowered the level and closed the difficulty menu.",
        "She held a spirit level. In the game, he lowered the level.",
        "She lowered the level. Later she held a spirit level.",
        "She lowered the level. On the bench lay a brass level, its bubble resting in the center.",
        "She held a spirit level. She lowered the level and earned a bonus.",
        "She held a spirit level. She went to the settings. The level tells me.",
        "She held a spirit level. In the difficulty selector she began with the level.",
        "He opened the difficulty selector, then lowered the level. He took out a spirit level.",
    ],
)
def test_closest_tool_must_precede_the_word_and_remain_relevant(scene):
    assert len(advisory_words(scene)) >= (2 if "In the game" in scene else 1)
    assert_disposition(scene, edit=False)


@pytest.mark.parametrize(
    "object_name",
    ["email", "notes", "report.txt", "sketch.png", "Word", "spreadsheet", "video", "mail", "code", "index.html"],
)
def test_an_object_without_an_article_can_still_be_saved(object_name):
    text = f"The building needed repairs. She opened {object_name}. She tried to save it."
    assert len(advisory_words(text)) == 1
    assert_disposition(text, edit=False)


@pytest.mark.parametrize(
    "text",
    [
        "She clicked “Watch this thing turn”.",
        "She selected the button named “Save them a trip”.",
        "He tapped the “Save them a trip” button.",
        "She clicked on 'Level the tripod'.",
        "She chose the icon labeled 'Level the tripod'.",
        "They activated the link named “Watch the engine turn”.",
        "She presses the button called “Save them a trip”.",
        "He was tapping on the “Level the tripod” control.",
        "He pushed the button marked Level the Tripod.",
        "She was selecting “Watch this thing turn”.",
        "They touched the button labelled “Save them a trip”.",
        "The man clicked the button labeled Level the Tripod.",
        "He clicked Watch This Thing Turn.",
    ],
)
def test_inflected_operations_keep_their_control_labels(text):
    assert len(signal_words(text)) == 1
    assert_disposition(text, edit=not text.startswith("He clicked Watch"))


@pytest.mark.parametrize(
    "text",
    [
        "She clicked her tongue and watched this thing turn.",
        "She tapped the brass button and watched this thing turn.",
        "He pressed the switch to turn the wheel.",
        "She chose to save them a trip.",
        "He selected the lens and went to level the tripod.",
        "She clicked “Close” and watched this thing turn.",
        "He tapped the door, then started to level the tripod.",
        "She clicked her tongue. “Save them a trip,” she said.",
        "He pushed the heavy load through the door.",
        "She touched the spirit level.",
        "She pressed the button and began to level the platform.",
    ],
)
def test_narrated_operation_ends_with_the_labeled_or_physical_object(text):
    assert not control_words(text)


@pytest.mark.parametrize(
    "operation",
    ["clicked", "tapped", "selected", "chose", "activated", "pressed", "pushed", "touched", "clicks", "is selecting"],
)
@pytest.mark.parametrize(
    "label", ["Turn The Wheel", "Watch This Thing Turn", "Save Them A Trip", "Level The Tripod", "Set The Level On The Workbench"]
)
def test_inflected_operations_can_introduce_a_title_without_quotes(operation, label):
    assert len(advisory_words(f"He {operation} {label}.")) == 1
    assert not control_words(f"He {operation} the red button and watched this thing turn.")


def test_intervening_measurement_does_not_reset_the_tool_reference():
    scene = "She held a spirit level. The level showed a slight tilt. She lowered the level and looked around."
    assert not control_words(scene)
    assert len(advisory_words(scene + " She started the next level.")) >= 1

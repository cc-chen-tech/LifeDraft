"""Keep literal actions and nearby game or interface instructions distinct."""

import pytest

from src.ai.quick_validator import quick_validate_story

from tests.compare_story_signals import advisory_words, assert_disposition, control_words, signal_words

pytestmark = pytest.mark.unit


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
    assert not control_words(story)
    assert quick_validate_story(story, language="en").passed
    for action in ("Click End Turn.", "Select Level.", "Pause the game.", "Press Save."):
        assert len(control_words(story + " " + action)) == 1
        assert len(control_words(action + " " + story)) == 1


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
    assert advisory_words(action)
    assert_disposition(action, edit=False)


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
    assert len(control_words(text)) == 1


@pytest.mark.parametrize("direction", ["twice to the left", "once to the right", "three times to port", "twice clockwise"])
def test_counted_rotations_still_require_a_verb(direction):
    sentence = f"Turn it {direction}."
    assert not control_words(sentence)
    assert advisory_words(f"On your turn it {direction} lit up.")
    assert control_words("Click " + sentence)
    assert control_words("It began to turn on its axis. Click " + sentence)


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
    assert signal_words(label)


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
    assert len(signal_words(scene)) == 2


@pytest.mark.parametrize("context", ["He rolled the dice.", "She moved a pawn.", "She played a card."])
def test_prior_game_does_not_make_every_later_action_a_turn(context):
    assert not control_words(context + " She walked out to the shed. The lock clicked on the second turn.")
    assert not control_words(context + " He tried the lock. The door gave on the second turn.")
    assert not control_words(context + " She climbed the stairs. The fifth turn opened onto a landing.")


@pytest.mark.parametrize("marks", ['""', "“”", "''", "‘’"])
@pytest.mark.parametrize("speaker", ["", "she asked. ", "Mara said, following his gesture. "])
@pytest.mark.parametrize(
    "reply",
    [
        "The wheel beside the door.",
        "The key in the lock.",
        "The iron crank on your left, by the wall.",
        "The wheel. It is stiff from years in the rain, so use both hands and push gently until you feel it loosen.",
        "The lever under the old carpenter's bench. It's behind the broken lamp.",
        "The wheel beside the door. " + "There is no hurry. " * 26 + "Use both hands.",
    ],
)
def test_the_complete_physical_reply_supplies_location_and_balanced_quotes(marks, speaker, reply):
    exchange = f"{marks[0]}Turn what?{marks[1]} {speaker}{marks[0]}{reply}{marks[1]}"
    assert not control_words(exchange)
    assert quick_validate_story(exchange, language="en").passed
    assert len(control_words(exchange + " End the turn.")) == 1
    assert control_words("Click " + exchange)


@pytest.mark.parametrize("marks", ['""', "“”", "''", "‘’"])
@pytest.mark.parametrize(
    "ending",
    [
        "Roll the dice.",
        "Move a pawn.",
        "The next button is on the left.",
        "Pick a bonus.",
        "Spend two action points.",
        "Then draw a card.",
        "Check the menu.",
        "Select the icon.",
        "Your turn is over.",
    ],
)
def test_closing_quote_must_not_hide_gameplay_beyond_the_clue_window(marks, ending):
    lead = f"{marks[0]}Turn what?{marks[1]} she asked. {marks[0]}The wheel beside the door. "
    exchange = lead + "It is stiff from the rain. " * 7 + ending + marks[1]
    assert control_words(exchange) == (["'icon'"] if ending == "Select the icon." else [])
    assert "'Turn'" in signal_words(exchange)


@pytest.mark.parametrize(
    "answer",
    [
        '“The wheel in the alley."',
        "“The wheel beside the door.",
        "“The wheel in the shed. “Which one?”",
        "“The wheel beside the door.\n“Anything else?”",
        "“The wheelhouse on the pier.”",
        "“The next card beside the wheel.”",
        "“The wheel of bonus points.”",
        "“The key in the lock. Click the button.”",
    ],
)
def test_quoted_answer_cannot_cross_a_speaker_change_or_label(answer):
    text = "“Turn what?” she asked. " + answer
    assert control_words(text) == (["'button'"] if "Click the button." in answer else [])
    assert "'Turn'" in signal_words(text)


@pytest.mark.parametrize(
    "detail",
    [
        "Turn it twice to the left.",
        "Give it a quarter turn.",
        "Make it turn freely again.",
        "It turns the brass gear.",
        "The one that points north.",
        "The pin on its right moves with the wind.",
        "It won't move until the sun hits the window.",
    ],
)
def test_another_physical_action_in_the_answer_is_not_a_game_instruction(detail):
    speech = f'"Turn what?" she asked. "The wheel by the door. {detail}"'
    assert not control_words(speech)
    assert len(control_words(speech + " End your turn.")) == 1


@pytest.mark.parametrize(
    "detail",
    [
        "Click Start.",
        "Select Continue.",
        "Tap Load.",
        "Click Save.",
        "End your turn.",
        "It costs two turns.",
        "Press Next to continue.",
        "Then take the next turn and draw a card.",
        "It awards three points.",
    ],
)
def test_a_command_in_the_reply_does_not_qualify_the_question(detail):
    text = f'"Turn what?" she asked. "The wheel beside the door. {detail}"'
    assert any("'Turn'" in item for item in signal_words(text))


@pytest.mark.parametrize("marks", ['""', "“”", "''", "‘’"])
@pytest.mark.parametrize(
    "reply",
    [
        "The wheel.\nUse both hands.",
        "The wheel.\r\nIt was a token of respect from my father.",
        "The key. Push the end into the lock.",
        "The key. Press the end of the pin against the catch.",
        "The lever. Push the back of the chair against it.",
        "The key. She tapped the end of it.",
        "The wheel. The card from home is under it.",
        "The wheel beside the guards' platform. It's stiff.",
        "The wheel beside the guards’ platform.\nIt's stiff.",
    ],
)
def test_physical_replies_allow_line_breaks_and_ordinary_objects(marks, reply):
    exchange = f"{marks[0]}Turn what?{marks[1]} {marks[0]}{reply}{marks[1]}"
    assert quick_validate_story(exchange, language="en").passed
    assert len(signal_words(exchange + " Press Next to end your turn.")) >= 1


@pytest.mark.parametrize("marks", ['""', "“”", "''", "‘’"])
@pytest.mark.parametrize(
    "instruction",
    [
        "Press Next to continue.",
        "Press\nNext to continue.",
        "Push the End button.",
        "Tap 'End'.",
        "Click the End.",
        "Spend your tokens.",
        "He spent his token.",
        "Choose the next card.",
        "She moved her token.",
        "Collect two more tokens.",
        "Gain a token.",
        "Move the token to the next space.",
        "Then draw a card.",
    ],
)
def test_check_commands_after_possessives_through_the_end_of_the_answer(marks, instruction):
    apostrophe = "’" if marks[0] == "‘" else "'"
    start = f"{marks[0]}Turn what?{marks[1]} {marks[0]}The wheel beside the guards{apostrophe} platform."
    for separator in (" ", "\n"):
        exchange = start + separator + instruction + marks[1]
        assert any("'Turn'" in item for item in signal_words(exchange))
        assert_disposition(exchange, edit=instruction.startswith(("Press", "Push", "Tap", "Click")))


@pytest.mark.parametrize("marks", ['""', "“”", "''", "‘’"])
def test_line_break_cannot_borrow_the_next_speakers_quote(marks):
    text = f"{marks[0]}Turn what?{marks[1]} {marks[0]}The wheel.\n{marks[0]}Which one?{marks[1]}"
    assert advisory_words(text)


@pytest.mark.parametrize("marks", ["''", "‘’"])
def test_s_before_a_speech_tag_is_not_a_possessive(marks):
    text = f"{marks[0]}Turn what?{marks[1]} {marks[0]}The brass gears{marks[1]} she said."
    assert not control_words(text)


@pytest.mark.parametrize("marks", ['""', "“”", "''", "‘’"])
@pytest.mark.parametrize(
    "action",
    [
        "Give it two turns clockwise.",
        "Give it one turn clockwise.",
        "Give it one full turn.",
        "Give it one turn.",
        "The turn of the key was audible.",
        "Turn it once.",
        "Turn it slowly.",
        "It needs two turns clockwise.",
        "Give it two turns clockwise and one turn back.",
        "Give the brass crank 3 turns counter-clockwise.",
        "Give the key one full turn.",
        "Give it three turns to the right.",
        "Two turns clockwise, then one turn to the left.",
        "Two turns of the wheel should do it.",
        "She gave it two turns.",
        "Rotate it 2 turns.",
        "Give it two\nturns clockwise.",
    ],
)
def test_a_number_can_measure_physical_rotations_in_a_reply(marks, action):
    text = f"{marks[0]}Turn what?{marks[1]} {marks[0]}The wheel. {action}{marks[1]}"
    assert quick_validate_story(text, language="en").passed
    assert not control_words(text)
    assert len(control_words(text + " End your turn.")) == 1
    assert control_words("Click " + text)


@pytest.mark.parametrize(
    "resource",
    [
        "It costs two turns.",
        "You have 2 turns left.",
        "It earns two extra turns.",
        "She won two more turns.",
        "It will cost two whole turns.",
        "Click Give the Wheel One Full Turn.",
        "Tap Turn It Once.",
        "Spend two turns.",
        "Give her two turns.",
        "Give them two turns.",
        "Give it two turns to win.",
        "The next two turns are free.",
        "You gain two turns clockwise.",
        "Click Next.",
        "Roll the dice.",
        "Move the pawn.",
    ],
)
def test_a_physical_rotation_cannot_hide_another_count_or_action(resource):
    for detail in (resource, "Give it two turns clockwise. " + resource, resource + " Give it two turns clockwise."):
        text = f'"Turn what?" "The wheel. {detail}"'
        assert any("'Turn'" in item for item in signal_words(text))
        assert_disposition(text, edit=resource.startswith(("Click", "Tap")))


@pytest.mark.parametrize(
    "text",
    [
        "Give them one turn.",
        "Give it one turn to win.",
        "Give him one turn clockwise on the board.",
        "The wheel. Give it one turn to win.",
        "Tap Give the Brass Crank One Full Turn.",
        "On your turn it slowly sank.",
    ],
)
def test_an_unresolved_pronoun_or_a_control_does_not_establish_rotation(text):
    assert signal_words(text)


@pytest.mark.parametrize("marks", ["''", "‘’"])
@pytest.mark.parametrize(
    "attribution",
    ["she replied.", "he explained.", "Mara answered.", "the keeper insisted.", "she told the boy."],
)
def test_plural_answer_can_end_before_free_narration(marks, attribution):
    for noun in ("gears", "brass gears", "handles beside the stairs"):
        text = f"{marks[0]}Turn what?{marks[1]} {marks[0]}The {noun}{marks[1]} {attribution}"
        assert quick_validate_story(text, language="en").passed
        assert not control_words(text + f" {marks[0]}Which ones?{marks[1]}")
        assert len(control_words(text + " End your turn.")) == 1


@pytest.mark.parametrize("marks", ["''", "‘’"])
@pytest.mark.parametrize("item", ["the guards", "the workers", "the engineers"])
def test_possessive_in_a_single_quoted_answer_needs_its_own_closing_mark(marks, item):
    text = f"{marks[0]}Turn what?{marks[1]} {marks[0]}The wheel by {item}{marks[1]} platform."
    assert not control_words(text + marks[1])
    assert control_words(text + " Press Next." + marks[1])
    assert control_words(text + " Press Next.")
    assert control_words(text + " Press Next.\n" + marks[0] + "Which one?" + marks[1])


@pytest.mark.parametrize(
    "motion",
    [
        "Push back until it clicks.",
        "Press back against the wall.",
        "She pushed back against it.",
        "He pressed back until it moved.",
        "Push back with both hands.",
        "Push back on the handle.",
        "Push back the bolt.",
        "Push back slowly.",
        "Press the end firmly into the lock.",
        "It clicked back into place.",
        "The one beside the warning sign.",
        "The one under the panel.",
        "The one with the brass label.",
    ],
)
def test_a_directional_complement_is_not_a_back_control(motion):
    line = f'"Turn what?" "The wheel. {motion}"'
    assert not control_words(line)
    assert quick_validate_story(line, language="en").passed
    assert control_words(line[:-1] + ' Press Next."')


@pytest.mark.parametrize(
    "command",
    [
        "Click Back.",
        "Press Back to return.",
        "Tap back.",
        "Push the Back button.",
        "Press ‘Back’ until it clicks.",
        "Tap Back on the screen.",
        "The menu tells you to press Back.",
        "Push back to return to the previous page.",
    ],
)
def test_back_labels_and_adjacent_commands_still_count(command):
    line = f'"Turn what?" "The wheel. Push back until it clicks. {command}"'
    assert [term.lower() for term in control_words(line)] == ["'back'"]
    assert control_words(line.split(command)[0]) == []


@pytest.mark.parametrize("who", ["us", "me", "him", "her", "them", "you"])
@pytest.mark.parametrize("amount", ["a", "one", "1"])
def test_explicit_mechanical_unit_beats_recipient_but_does_not_hide_an_allocation(who, amount):
    plain = f"Give {who} {amount} turn"
    assert advisory_words(plain + ".")
    for obj in ("the wheel", "the key", "the brass crank"):
        request = f"{plain} of {obj}."
        assert quick_validate_story(request, language="en").passed
        assert not control_words(f'"Turn what?" "The wheel. {request}"')
        assert control_words("Click " + request)
        assert control_words(request + " End your turn.")


@pytest.mark.parametrize("ending", ["at the wheel", "of phrase", "in the road"])
def test_allocation_check_preserves_an_already_identified_sense(ending):
    assert not control_words(f"Give me a turn {ending}.")


@pytest.mark.parametrize(
    "physical",
    [
        "The wheel beside the screen door.",
        "The wheel. The button on your coat is caught in it.",
        "The wheel beside the old window screen.",
        "The wheel. The brass button on her sleeve caught in a spoke.",
        "The crank on the screen door.",
        "The key beside the last link in the chain.",
        "The wheel. Her shirt button fell into the gap.",
    ],
)
def test_a_location_or_an_article_of_clothing_is_not_in_itself_a_control(physical):
    exchange = f'"Turn what?" "{physical}"'
    assert not control_words(exchange)
    assert quick_validate_story(exchange, language="en").passed
    assert control_words(exchange[:-1] + ' Press Next to continue."')
    assert control_words(exchange[:-1] + ' Click the button."') == ["'button'"]


@pytest.mark.parametrize(
    "label",
    [
        "The wheel on the screen.",
        "The wheel. The screen says to continue.",
        "The wheel. Use the Next button.",
        "The wheel. Click the button.",
        "The wheel. Tap the button labeled Continue.",
        "The wheel. Select the linked icon.",
        "The wheel. The button marked Next is on the right.",
        "The wheel. Activate the control.",
    ],
)
def test_an_interface_in_a_reply_cannot_change_the_question(label):
    exchange = f'"Turn what?" "{label}"'
    instruction = label in {
        "The wheel. Click the button.", "The wheel. Select the linked icon.", "The wheel. Activate the control.",
    }
    assert not any("'Turn'" in word for word in control_words(exchange))
    assert_disposition(exchange, edit=instruction)


@pytest.mark.parametrize(
    "movement",
    [
        "Give the wheel one full turn",
        "Give the brass crank one complete turn",
        "Give us one turn of the key",
        "Turn it twice to the left",
        "The lock clicked on the second turn of the key",
        "The mechanism answered with a grinding turn",
        "Can the crank turn freely",
        "He made the rotor turn slowly",
        "The light made the dust turn gold",
    ],
)
@pytest.mark.parametrize(
    "effect",
    [
        "to earn five points",
        "to receive a bonus",
        "on the screen",
        "to draw a card",
        "and click the Next button",
        "to earn 15 points",
        "to collect two tokens",
        "and press Next",
        "to win",
        "and tap Continue",
    ],
)
def test_a_physical_action_with_a_local_reward_move_or_control_is_not_exempt(movement, effect):
    assert not control_words(movement + ".")
    text = f"{movement} {effect}."
    assert signal_words(text)
    assert_disposition(text, edit=effect.startswith(("and click", "and press", "and tap")))


@pytest.mark.parametrize("prior", ["He rolled the dice.", "She played a card.", "He moved a pawn."])
@pytest.mark.parametrize("motion", ["The lock clicked on the second turn", "The door gave on the third turn"])
def test_a_specific_unit_disambiguates_a_turn_after_a_move(prior, motion):
    lead = f"{prior} {motion}"
    assert advisory_words(lead + ".")
    for part in ("the key", "the brass crank"):
        scene = f"{lead} of {part}."
        assert not control_words(scene)
        assert quick_validate_story(scene, language="en").passed
        assert len(control_words(scene + " End your turn.")) == 1
        assert advisory_words(f"{lead} of {part} to earn five points.")
    assert control_words(f"{prior} Click {motion} of the key.")


@pytest.mark.parametrize(
    "physical",
    [
        "Give the key a turn to open the control panel.",
        "Give the key one full turn to unlock the control panel.",
        "The control panel creaked as she gave the key a turn.",
        '"Turn what?" "The key beside the control panel."',
        '"Turn what?" "The wheel at the top of the screen door."',
        '"Turn what?" "The wheel by the corner of the window."',
        '"Turn what?" "The wheel at the bottom of the page in the manual."',
    ],
)
def test_a_physical_panel_and_its_surroundings_do_not_imply_an_interface(physical):
    assert not control_words(physical)
    assert quick_validate_story(physical, language="en").passed
    assert len(signal_words(physical + " Tap Next to end your turn.")) >= 1


@pytest.mark.parametrize(
    "location",
    [
        "in the app",
        "inside the app",
        "at the top of the screen",
        "in the top right corner of the screen",
        "at the bottom of the display",
        "in the middle of the touchscreen",
        "within the left pane of the app",
        "on the control panel",
        "in the sidebar",
        "on the toolbar",
    ],
)
def test_virtual_location_is_evidence_in_and_out_of_dialogue(location):
    for text in (f'"Turn what?" "The wheel {location}."', f"Give the key a turn {location}."):
        assert advisory_words(text)
        assert_disposition(text, edit=False)

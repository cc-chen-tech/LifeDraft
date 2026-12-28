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


@pytest.mark.parametrize("prefix", ["Click ", "Select ", "Tap the button marked ", "Press Next "])
@pytest.mark.parametrize(
    "label",
    [
        "At the Hairpin Turn",
        "By a Hairpin Turn",
        "Near the Hairpin Turn",
        "After the Hairpin Turn",
        "Beyond the Hairpin Turn",
        "Before the Sharp Turn of Phrase",
        "After a Sudden Turn in the Weather",
        "At the Sharp Turn in the Road",
        "Make a Hairpin Turn",
        "Take the Hairpin Turn",
        "Stop at the Hairpin Turn",
        "At the First Turn of the Road",
    ],
)
def test_a_route_label_includes_its_location_and_action(prefix, label):
    assert len(QuickValidator()._check_forbidden_words(prefix + label + ".", "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "At the hairpin turn, he stopped.",
        "She heard a click at the hairpin turn.",
        "There was a soft click near the hairpin turn.",
        "They heard a tap by a hairpin turn.",
        "She heard a click before a sudden turn in the weather.",
        "Click the button marked Continue. Stop at the hairpin turn.",
        "With a click she could turn the lights on.",
        "She watched him turn the radio down.",
        "The two mechanics turn the pump on.",
        "The guards turn the lights off at midnight.",
        "The children turn the lights on every evening.",
        '"I turn the radio on at six," he said.',
        "She waited for him to turn the engine off.",
        "Turn the lights on the moment you arrive.",
        "Someone told her to turn the radio down.",
        "First turn the heater on, then turn the stove off.",
        "Turn down the heat.",
        "Please turn up the volume.",
        "Then turn it the rest of the way.",
        "She saw her turn the lights on.",
        "He heard her turn the radio on.",
        "The guard helped her turn the engine off.",
        "She made her turn the pump on.",
        "They often hear her turn the heater off.",
        "They could hear her turn the lights on.",
    ],
)
def test_physical_actions_can_appear_beside_a_gesture_or_a_new_clause(text):
    assert quick_validate_story(text, language="en").passed


@pytest.mark.parametrize(
    "text",
    [
        "On your turn the lights on the screen will flash.",
        "When it is your turn the lights on the board flash.",
        "On my last turn the lamps on the dashboard went out.",
        "On his third turn the fan on the table started.",
        "At the start of her turn the radio on the desk crackled.",
        "On Mara's turn the lights on the screen flashed.",
        "On their last remaining turn the lights on the panel went dark.",
        "After each turn the lights on the console change.",
        "During the next turn the lights on the board stay on.",
        "On the first turn the lights on the board will flash.",
        "On your bonus turn the heater on the wall will start.",
        "On your turn the volume on the panel changes.",
        "On her turn the radio down the hall went silent.",
        "Wait for your turn on the pump.",
        "She spent her last turn on the radio.",
        "She lost her extra turn on the stove.",
        "He used his turn on the generator.",
        "Press Turn the Lights On.",
        "Click You Can Turn the Radio Down.",
        "Click Make Her Turn the Lights On.",
        "Press Hear Her Turn the Pump On.",
        "When it is her turn the lights on the board will flash.",
        "He helped with her turn on the radio.",
        "Click Please Turn On the Pump.",
        "He spent the turn off the engine.",
    ],
)
def test_a_device_in_the_next_clause_cannot_turn_a_move_into_a_switch(text):
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


def test_switching_off_a_radio_does_not_exempt_narration_from_perspective_checks():
    check = quick_validate_story("I turn the radio on at six.", language="en")
    assert [issue.code for issue in check.hard_findings] == ["FIRST_PERSON_NARRATION"]


@pytest.mark.parametrize(
    "text",
    [
        "She climbed the stairs and reached the first turn while two men played chess.",
        "She walked along the road and reached the first turn, where a child was moving a pawn.",
        "He climbed the stairs. At the first turn, two men were playing chess.",
        "They followed the road. At the second turn he saw a child moving a pawn.",
        "She followed the road. She reached the second turn while two men played chess.",
        "She climbed the stairs and at the second turn she saw him play a card.",
        "While two men played chess, she climbed the stairs and approached the first turn.",
        "She passed two men playing chess, climbed the stairs and reached the first turn.",
        "On the first turn in the road two men sat playing chess.",
        "He reached the first turn on the winding staircase, where a man played a card.",
        "She reached the first turn. Two boys on the stairs were playing chess.",
        "Two boys played chess. She reached the first turn on the stairs.",
        "At the first turn, a boy sitting on the steps moved a pawn.",
        "On the road she reached the second turn, watching a boy moving a pawn.",
        "On the first turn she saw two men playing chess on the stairs.",
        "They climbed the stairs. On the first turn, they noticed a child moving a pawn.",
        "At the first turn they saw a chess club playing chess along the road.",
        "He walked up the stairs and made the first turn while playing chess.",
        "She followed the path and made the first turn, where playing chess was allowed.",
        "They went up the stairs and made the first turn after playing a card.",
    ],
)
def test_a_board_game_in_the_scene_is_independent_of_the_route(text):
    validator = QuickValidator()
    assert quick_validate_story(text, language="en").passed
    assert len(validator._check_forbidden_words(text + " On your turn, move a pawn.", "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "They sat on the stairs and played a card on the first turn.",
        "The child on the road moved a pawn on the first turn.",
        "They sat on the stairs and on the first turn he moved a pawn.",
        "The staircase was dark. During the first turn he played a card.",
        "While sitting on the steps, she moved a pawn during the second turn.",
        "They climbed the stairs. On the third turn, she played a card.",
        "On the first turn he moved a pawn. The stairs were dark.",
        "She walked along the path. They played chess. She made the first turn.",
        "The stairs were dark. He made the first turn and moved a pawn.",
        "She climbed the stairs. Click Reach the First Turn while they play chess.",
        "She climbed the stairs and spent the first turn playing chess.",
        "The stairs were busy. On the first turn she quickly moved a pawn.",
        "On the second turn the boy will slowly move a pawn. The stairs were dark.",
        "She climbed the stairs. On the first turn she rolled a die.",
    ],
)
def test_only_a_board_action_linked_to_this_turn_counts_as_play(text):
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "She felt a gentle push move the heavy load across the floor.",
        "She watched the tap lower the water level in the tank.",
        "He felt a push raise the heavy load.",
        "She saw the tap raise the water level.",
        "They saw a single push activate the alarm system.",
        "They watched one push move the heavy load.",
        "She felt a soft touch keep the tray level.",
        "She heard a click start the heating system.",
        "She watched the tap lower the water level and heard a click.",
        "A slight push could move the heavy load.",
        "With one tap she could lower the water level.",
        "Did a gentle push move the heavy load?",
        "He watched a button press start the heating system.",
        "She saw a push lift the heavy load.",
        "They heard a click start the engine and raise the water level.",
        "Click Open the Door. Turn the key.",
        "Press the handle to turn the lock.",
        "She heard the tap open and saw the water level rise.",
    ],
)
def test_a_physical_gesture_can_govern_a_bare_verb(text):
    validator = QuickValidator()
    assert quick_validate_story(text, language="en").passed
    assert len(validator._check_forbidden_words(text + " Tap Lower the Water Level.", "en")) == 1


@pytest.mark.parametrize(
    "prefix",
    [
        "Push ",
        "Tap ",
        "Click ",
        "Select ",
        "Press the button marked ",
        "The sign read Click ",
        "The prompt said Tap ",
        "On the panel click ",
        "Click Next ",
    ],
)
@pytest.mark.parametrize(
    "action",
    [
        "Move the Heavy Load",
        "Lower the Water Level",
        "Start the Heating System",
        "Lift the Heavy Load",
        "Start the Engine and Raise the Water Level",
        "Use Words to Turn the Key",
        "Use the Brass Key to Turn the Lock",
    ],
)
def test_verb_phrases_are_still_part_of_a_control(prefix, action):
    assert len(QuickValidator()._check_forbidden_words(prefix + action + ".", "en")) == 1


@pytest.mark.parametrize("mechanism", ["the dial", "the knob", "the brass key", "the wheel"])
@pytest.mark.parametrize("amount", ["one", "one more", "a", "a stiff", "one slow"])
@pytest.mark.parametrize("device", ["radio", "engine", "generator", "pump"])
def test_physical_rotation_can_be_located_on_a_device(mechanism, amount, device):
    action = f"give {mechanism} {amount} turn on the {device}"
    text = f"She gave {mechanism} {amount} turn on the {device}."
    assert quick_validate_story(text, language="en").passed
    validator = QuickValidator()
    assert len(validator._check_forbidden_words(f"Click {action}.", "en")) == 1
    assert len(validator._check_forbidden_words(text + " Spend one turn on the radio.", "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "She gave the dial one more turn on the radio and rolled the dice.",
        "He spent one more turn on the engine.",
        "She used her next turn on the pump.",
        "On her next turn the lights on the screen went dark.",
        "On the last turn the engine on the board was disabled.",
        "Click Give the Knob One More Turn on the Radio.",
    ],
)
def test_a_nearby_device_does_not_override_a_cost_or_action(text):
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "label",
    [
        "New System of Gears",
        "the Old System of Gears",
        "Large Load on the Roof",
        "the Unusually Heavy Load on the Beam",
        "the Damaged Hydraulic System",
        "the Old Hand-Cranked System of Pulleys",
        "the Local Soccer Game",
        "a New Game of Cricket",
        "an Excellent Football Player",
        "the Old Brass Spirit Level",
        "the Old Camera Level",
        "the Wooden Tray Level",
        "the Bright Red Record Player",
        "the Brass Level, its bubble resting off center",
        "the New Power System",
    ],
)
def test_an_adjective_in_a_control_does_not_hide_an_ordinary_noun(label):
    validator = QuickValidator()
    for start in ("Click", "Select", "Tap the button marked", "Press Next", "Choose", "Click Inspect"):
        assert len(validator._check_forbidden_words(f"{start} {label}.", "en")) == 1, start


@pytest.mark.parametrize(
    "sentence",
    [
        "A new system of gears turned beneath the floor.",
        "She tugged at the old system of gears.",
        "There was a large load on the roof.",
        "The gear made a click inside the old system of gears.",
        "He heard a faint click from the damaged hydraulic system.",
        "She felt a gentle push move the unusually heavy load.",
        "He saw the tap lower the water level.",
        "A single push could start the new heating system.",
        "They watched a local soccer game.",
        "They found an excellent football player.",
        "The new record player made a satisfying click.",
        "She heard the old record player click. The new system of gears hummed.",
    ],
)
def test_adjectives_and_physical_gestures_can_describe_ordinary_nouns(sentence):
    validator = QuickValidator()
    assert quick_validate_story(sentence, language="en").passed
    assert len(validator._check_forbidden_words(sentence + " Click the Old System of Gears.", "en")) == 1


@pytest.mark.parametrize(
    "governor",
    [
        "had", "has", "will have", "lets", "let", "will let", "helped", "helps", "made", "makes",
        "saw", "sees", "watched", "watches", "heard", "hears", "felt", "feels",
    ],
)
def test_the_operator_of_a_device_can_be_an_object_pronoun(governor):
    validator = QuickValidator()
    for pronoun in ("him", "her", "them"):
        for action in ("turn off the light", "turn on the radio", "turn the radio down"):
            sentence = f"He {governor} {pronoun} {action}."
            assert not validator._check_forbidden_words(sentence, "en"), sentence
            assert len(validator._check_forbidden_words("Click " + sentence, "en")) == 1, sentence


@pytest.mark.parametrize(
    "sentence",
    [
        "He waited for her turn on the radio.",
        "He said it was her turn on the pump.",
        "On her turn the light on the screen flashed.",
        "She used her turn on the engine.",
        "She lost her last remaining turn on the generator.",
        "They let her turn on the radio and rolled the dice.",
    ],
)
def test_device_operator_cues_do_not_suppress_independent_game_turns(sentence):
    assert len(QuickValidator()._check_forbidden_words(sentence, "en")) == 1


@pytest.mark.parametrize(
    "location", ["at", "near", "by", "before", "after", "past", "on", "in", "above", "below", "around", "beyond"]
)
@pytest.mark.parametrize(
    "bend",
    ["the first turn of the road", "the second turn of the stairs", "the south turn of the path"],
)
def test_a_sound_near_a_named_bend_is_not_a_click_instruction(location, bend):
    validator = QuickValidator()
    phrase = f"{location} {bend}."
    for prefix in ("She heard a click", "She heard a tap", "He felt a firm push", "There was a soft click"):
        text = f"{prefix} {phrase}"
        assert quick_validate_story(text, language="en").passed, text
        assert len(validator._check_forbidden_words(text + " Click " + phrase, "en")) == 1
    for prompt in ("Click", "Tap", "The sign read Click", "Press the button marked", "On the panel click"):
        assert len(validator._check_forbidden_words(f"{prompt} {phrase}", "en")) == 1, prompt


@pytest.mark.parametrize(
    "scene",
    [
        "On the stairs, she heard a click at the first turn.",
        "On the road he felt a nudge and a push beyond the second turn.",
        "She took the first turn in the road. She heard a tap near the first turn.",
        "She went down the stairs. There was a loud click at the second turn.",
        "She heard a click at the first turn. The narrow road was dark.",
    ],
)
def test_a_sound_can_mark_a_bend_identified_by_a_nearby_route(scene):
    validator = QuickValidator()
    assert not validator._check_forbidden_words(scene, "en")
    assert len(validator._check_forbidden_words(scene + " She spent the first turn.", "en")) == 1


@pytest.mark.parametrize(
    "scene",
    [
        "She heard a click on the first turn and rolled the dice.",
        "He heard a click on the second turn and won the match.",
        "The prompt said Click On the First Turn of the Road.",
        "She heard a tap. Click near the second turn of the stairs.",
        "The road was dark. Press Next At the First Turn.",
        "Click on First Turn the key.",
        "Click on the button marked At the First Turn of the Road.",
        "She heard a tap. The screen displayed Tap at the first turn of the path.",
    ],
)
def test_route_sounds_do_not_exempt_actual_prompts_or_moves(scene):
    assert len(QuickValidator()._check_forbidden_words(scene, "en")) == 1


@pytest.mark.parametrize(
    "actor",
    [
        "She watched him", "He saw her", "They heard them", "She helped us", "He made me",
        "They let the men", "She saw the young men", "They", "We can", "She could", "He tried to",
    ],
)
@pytest.mark.parametrize(
    "action",
    [
        "push the unusually heavy load across the floor",
        "touch the old record player",
        "touch the record player",
        "push the heavy load",
        "tap the old heating system",
        "press the spirit level against the door",
        "touch the system of pulleys",
    ],
)
def test_a_transitive_gesture_with_a_physical_actor_is_not_an_instruction(actor, action):
    sentence = f"{actor} {action}."
    validator = QuickValidator()
    assert not validator._check_forbidden_words(sentence, "en"), sentence
    assert len(validator._check_forbidden_words(sentence + " Push the heavy load.", "en")) == 1
    assert len(validator._check_forbidden_words("Click " + sentence, "en")) == 1


@pytest.mark.parametrize(
    "scene",
    [
        "She watched him push the button marked Heavy Load.",
        "They saw the children touch the icon named Old Record Player.",
        "He saw them press the button labeled Spirit Level.",
        "They touch the option called Old Record Player.",
        "She watched him push Next Level.",
        "She watched him touch the level-up button.",
        "She watched him tap the load menu.",
        "They pressed the button. Push the unusually heavy load.",
        "The instructions said Touch the old record player.",
        "On the panel press the spirit level.",
        "The prompt told him Push the heavy load.",
        "Click on the icon labeled Touch the Old Record Player.",
        "They watched him push “Heavy Load”.",
    ],
)
def test_a_visible_control_or_reported_instruction_still_takes_priority(scene):
    expected = 2 if "option" in scene else 1
    assert len(QuickValidator()._check_forbidden_words(scene, "en")) == expected


@pytest.mark.parametrize(
    "verb",
    ["Make", "Have", "Let", "Watch", "See", "Hear", "Help", "She watched", "He had", "They will let"],
)
@pytest.mark.parametrize(
    "operator",
    ["the children", "the guards", "the two young mechanics", "her brother", "a stranger", "them", "Mira"],
)
def test_a_device_label_can_include_an_operator_noun_phrase(verb, operator):
    validator = QuickValidator()
    for action in ("turn on the pump", "turn the radio down", "turn the lights off"):
        phrase = f"{verb} {operator} {action}."
        assert not validator._check_forbidden_words(phrase, "en"), phrase
        for command in ("Click", "Press Next", "Select the button marked", "The sign read Tap"):
            label = f"{command} {phrase}"
            assert len(validator._check_forbidden_words(label, "en")) == 1, label


@pytest.mark.parametrize(
    "sentence",
    [
        "He had the first turn on the radio.",
        "She had her last remaining turn on the pump.",
        "She watched her last turn on the radio.",
        "They had another turn on the engine.",
        "They saw the guards turn on the pump and rolled the dice.",
        "The guards had one more turn on the pump.",
        "He heard the children. Click Turn on the radio.",
    ],
)
def test_an_earlier_verb_does_not_override_a_possessive_turn_or_another_command(sentence):
    assert len(QuickValidator()._check_forbidden_words(sentence, "en")) == 1


@pytest.mark.parametrize(
    "operator",
    ["the first guard", "the new mechanic", "the children", "the tall man", "her brother", "him"],
)
def test_the_operator_can_be_the_object_of_a_request(operator):
    validator = QuickValidator()
    for verb in ("Ask", "Tell", "She asked", "He told", "They will remind"):
        action = f"{verb} {operator} to turn on the lights."
        assert not validator._check_forbidden_words(action, "en"), action
        assert len(validator._check_forbidden_words("Click " + action, "en")) == 1, action


@pytest.mark.parametrize(
    "text",
    [
        "He had her first turn on the radio.",
        "She watched her only turn on the generator.",
        "She watched her first turn on the lights.",
        "He had her very first turn on the radio.",
        "He had one remaining turn on the pump.",
        "She had the last remaining turn on the engine.",
        "The prompt told him to touch the old record player.",
        "The screen instructed them to push the heavy load.",
    ],
)
def test_an_operator_is_not_a_turn_modifier_or_an_instruction(text):
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "He saw him lift a hand to touch the old record player.",
        "He reached out to touch the old record player.",
        "She leaned forward to press the spirit level against the sill.",
        "She watched the children gently push the heavy load.",
        "The workers had to push the unusually heavy load.",
    ],
)
def test_a_motion_can_introduce_a_physical_gesture(text):
    validator = QuickValidator()
    assert not validator._check_forbidden_words(text, "en")
    assert len(validator._check_forbidden_words(text + " Click Move the Heavy Load.", "en")) == 1


@pytest.mark.parametrize(
    "lead",
    [
        "She wanted to", "She asked him to", "He told the children to", "She needed to",
        "He decided to", "She was afraid to", "He was finally ready to", "He allowed her to",
        "He reminded her to", "They were eager to", "She got up to", "They encouraged the man to",
        "He seemed to", "She was going to", "The guards were about to", "She could hardly wait to",
        "She tried not to", "She was told to", "She wanted to gently", "For him to",
        "She heard a click and decided to", "With a click she was able to",
        "She had no reason to", "After a soft tap he started to",
    ],
)
@pytest.mark.parametrize(
    "action",
    [
        "touch the old record player", "push the unusually heavy load across the floor",
        "press the spirit level to the wall", "tap the heating system", "push a load of bricks",
    ],
)
def test_a_physical_infinitive_depends_on_its_clause(lead, action):
    validator = QuickValidator()
    text = f"{lead} {action}."
    assert not validator._check_forbidden_words(text, "en"), text
    assert len(validator._check_forbidden_words(text + f" Click {action}.", "en")) == 1


@pytest.mark.parametrize(
    "prefix",
    [
        "Click Try to", "Click She wanted to", "Tap Ask him to", "Press Next Tell the porter to",
        "Select the button marked Ask him to", "The sign read Click He had decided to",
        "The screen instructed her to", "The app asked him to", "The prompt told her to",
        "The instructions told him to", "The dialog reminded the guards to",
        "Use the button to", "Click here to", "Tap the icon to", "On the panel click Ask them to",
    ],
)
def test_an_infinitive_inside_an_explicit_instruction_stays_in_the_label(prefix):
    for action in ("push the unusually heavy load", "touch the old record player", "tap the cooling system"):
        text = f"{prefix} {action}."
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "text",
    [
        "She wanted to touch the icon labeled Old Record Player.",
        "She asked him to press the button named Heavy Load.",
        "She had to tap Next Level.",
        "She asked him to push the load button.",
        "She wanted to touch the level-up control.",
        "She asked him to tap the icon marked Old Heating System.",
        "She decided to touch the old record player. Press Save.",
        "The prompt told her to press the button. She wanted to touch the old record player. End your turn.",
    ],
)
def test_the_physical_object_still_needs_its_own_evidence_after_an_infinitive(text):
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "control", ["keyboard", "mouse", "pointer", "cursor", "trackpad", "controller", "touchscreen"]
)
def test_an_input_device_or_a_label_clause_is_not_a_physical_infinitive(control):
    validator = QuickValidator()
    for action in ("Press the Heavy Load", "Tap the Old Heating System", "Touch You can load the cart"):
        assert len(validator._check_forbidden_words(f"Use the {control} to {action}.", "en")) == 1


@pytest.mark.parametrize(
    "clause", ["You can load the cart", "Can we load the cart", "Keep the Camera Level", "Check the Power System"]
)
def test_an_infinitive_does_not_make_a_complete_label_a_physical_object(clause):
    assert len(QuickValidator()._check_forbidden_words(f"He was asked to tap {clause}.", "en")) == 1


@pytest.mark.parametrize(
    "lead",
    [
        "She did not", "She would sometimes", "He does not", "They do not", "The men did not",
        "She didn't", "He couldn’t", "The two guards wouldn't", "She would never again",
        "She might occasionally", "They would often", "The workers can barely", "He could not quite",
        "He should never", "She must not", "She could still", "They could very gently",
        "She’ll probably", "He'd sometimes", "The children sometimes", "They rarely",
        "His brothers", "The two mechanics", "We do sometimes", "Mira did not", "Mira would often",
        "Did she", "Would he ever", "Can the workers safely", "Why didn't the two guards",
        "They sometimes had to", "The children never", "She simply could not",
        "They will no longer", "She certainly wouldn't", "He would not even",
    ],
)
def test_subjects_and_auxiliaries_can_govern_transitive_gestures(lead):
    validator = QuickValidator()
    for action in (
        "touch the old record player", "push the unusually heavy load", "press the spirit level against the wall",
        "tap the old heating system", "push the heavy load", "touch the system of gears",
    ):
        text = f"{lead} {action}."
        assert not validator._check_forbidden_words(text, "en"), text
        for prompt in ("Click", "Press the button marked", "Tap Next"):
            assert len(validator._check_forbidden_words(f"{prompt} {text}", "en")) == 1, text


@pytest.mark.parametrize(
    "lead", ["", "Next ", "Please ", "Do ", "Do not ", "Never ", "Don't ", "On the panel ", "The screen said "]
)
def test_an_auxiliary_or_adverb_alone_does_not_prove_there_is_an_actor(lead):
    for action in ("touch the old record player", "push the heavy load", "press the spirit level"):
        assert len(QuickValidator()._check_forbidden_words(lead + action + ".", "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "She did not touch the icon marked Old Record Player.",
        "They would sometimes press the button marked Heavy Load.",
        "The guards would tap Next Level.",
        "She would sometimes touch the old record player. Click Save.",
        "He did not push the heavy load. End your turn.",
        "She did not touch the button labeled System of Gears.",
        "Did the guards touch the icon marked Old Record Player?",
    ],
)
def test_an_actor_does_not_excuse_a_control_or_an_independent_command(text):
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "lead",
    [
        "The sign said Do not", "The instructions say do not", "The screen says you should",
        "The prompt said Don't", "The screen will prompt her to", "The panel says You must",
        "From the settings", "In the settings", "The message said please do not",
    ],
)
def test_visible_instructions_keep_their_auxiliary(lead):
    assert len(QuickValidator()._check_forbidden_words(f"{lead} touch the old record player.", "en")) == 1


@pytest.mark.parametrize(
    "lead",
    [
        "Two sailors", "Their friends", "The porters", "A few men", "Several boys",
        "All the couriers", "Those women", "Her neighbors frequently", "Three apprentices often",
    ],
)
def test_a_plural_subject_can_govern_a_gesture_without_an_auxiliary(lead):
    validator = QuickValidator()
    text = f"{lead} push the heavy load."
    assert not validator._check_forbidden_words(text, "en"), text
    assert len(validator._check_forbidden_words("Click " + text, "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "She would sometimes reach over and touch the old record player.",
        "She did not stop and touch the old record player.",
        "She wanted to reach out and touch the old record player.",
        "He saw her stoop and push the heavy load.",
        "She could turn the key and touch the old record player.",
        "They could push the heavy load and touch the old record player.",
        "The two workers did not touch the door or push the heavy load.",
    ],
)
def test_coordinated_physical_actions_can_share_an_actor(text):
    validator = QuickValidator()
    assert not validator._check_forbidden_words(text, "en")
    assert validator._check_forbidden_words("Click " + text, "en")


@pytest.mark.parametrize(
    "text",
    [
        "Tap the icon and touch the old record player.",
        "Click Continue and press the spirit level.",
        "Use the keyboard to select the icon and push the heavy load.",
        "She would wait. Stop and touch the old record player.",
        "He could stop and press the button marked Heavy Load.",
    ],
)
def test_coordination_must_not_drop_an_explicit_instruction(text):
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "subject",
    [
        "I", "you", "he", "she", "it", "we", "they", "everyone", "everybody",
        "someone", "somebody", "anyone", "anybody", "nobody", "no one",
    ],
)
def test_gesture_subjects_are_recognized_inside_a_sentence(subject):
    validator = QuickValidator()
    for action in ("would never touch the old record player", "did not push the unusually heavy load"):
        clause = f"{subject} {action}."
        assert not validator._check_forbidden_words("She knew " + clause, "en"), clause
        assert not validator._check_forbidden_words("She knew " + clause.capitalize(), "en"), clause
        assert len(validator._check_forbidden_words("Click " + clause, "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "She knew you'd never touch the old record player.",
        "He thought you’d hardly ever push the heavy load.",
        "She knows you touch the old record player every night.",
        "She wondered whether you could push the unusually heavy load.",
        "If you touch the old record player it vibrates.",
        "She said you would never touch the old record player.",
        "He said you did not push the heavy load.",
        "He asked, “Could you gently press the spirit level against the frame?”",
        "She asked whether you’d ever touch the heating system.",
        "Why didn't you touch the old record player?",
    ],
)
def test_second_person_physical_actions_in_dialogue_and_reported_speech(text):
    validator = QuickValidator()
    assert not validator._check_forbidden_words(text, "en")
    assert len(validator._check_forbidden_words(text + " End your turn.", "en")) == 1


@pytest.mark.parametrize(
    "prefix",
    [
        "Click you would never", "Click you did not", "Tap you’d sometimes", "Press the button marked You never",
        "The screen says you should", "The instructions say you must", "The prompt said you'd never",
        "The instructions say you always", "The sign read You should", "The prompt said Do not",
    ],
)
def test_you_cannot_hide_a_label_or_screen_prompt(prefix):
    text = f"{prefix} touch the old record player."
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "lead",
    [
        "They both", "We all", "They each", "You two", "Both of them", "All three of us",
        "Both porters", "Two of the old guards", "He and his brother", "The men and women",
        "She saw them both", "His two daughters", "They themselves", "They all agreed to",
        "The guards would both", "They had each been told to", "They all used to",
        "When the wind dies down they both", "She knew we would all", "None of us would ever",
        "The porters on the second floor", "He could see both workers", "They took turns getting ready to",
        "Each evening the brothers", "Her friends and neighbors", "When they all",
    ],
)
def test_a_quantified_subject_does_not_make_physical_actions_into_commands(lead):
    validator = QuickValidator()
    for action in ("touch the old record player", "push the unusually heavy load", "tap the alarm system"):
        text = f"{lead} {action}."
        assert not validator._check_forbidden_words(text, "en"), text
        for command in ("Click", "Select the icon labeled", "The screen said Tap"):
            assert len(validator._check_forbidden_words(f"{command} {text}", "en")) == 1, text


@pytest.mark.parametrize(
    "order",
    [
        "Push", "Then push", "Please push", "Just push", "Now push", "Next push",
        "Immediately push", "Do not push", "Don't push", "To continue push",
        "To proceed, push", "If ready push", "On the panel push", "At the prompt push",
        "In the settings window push", "From the toolbar push", "Use the keyboard to push",
        "Click Try to push", "Tap the icon and push", "He read the instructions. Push",
        "He saw the men. Do not push", "The screen said you must push", "The sign said push",
        "The guard read aloud, “Push", "They stood still: push",
    ],
)
def test_an_order_keeps_its_own_context_even_next_to_a_physical_object(order):
    text = f"{order} the unusually heavy load."
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "text",
    [
        "They both touch the button marked Old Record Player.",
        "We all push the control labeled Heavy Load.",
        "They both touch the level-up icon.",
        "We each touch the load menu.",
        "The porters both push the heavy load. Push Save.",
        "They both touch the old record player. Click on Power System.",
        "We all push the heavy load before we end the turn.",
    ],
)
def test_a_quantifier_never_overrides_controls_or_turns(text):
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "lead",
    [
        "Under these instructions", "On the console", "On the control bar", "At this menu",
        "In the mobile app", "On the touch screen", "In the confirmation dialog",
        "•", "-", "1)", "1.", "Step 2:", "The screen read '", "The prompt said “",
    ],
)
def test_explicit_interface_locations_and_lists_introduce_instructions(lead):
    text = f"{lead} Push the heavy load."
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "lead",
    [
        "She would, of course,", "She will (if asked)", "He would—if he could—",
        "On Tuesdays, she would, of course,", "She might, if she wished, gently",
        "She did (against all advice) occasionally", "She did, once or twice,",
        "He saw both of them (still wearing gloves)", "She asked him, very quietly, to",
        "She could, for the first time, actually", "They both (even the younger one)",
        "The old man at the window would, as usual,", "She could (with help) easily",
        "He could — even with one hand —", "She would, now and then, (as he recalled)",
    ],
)
def test_parenthetical_breaks_do_not_make_an_action_imperative(lead):
    validator = QuickValidator()
    for action in ("touch the old record player", "push the heavy load", "tap the old alarm system"):
        text = f"{lead} {action}."
        assert not validator._check_forbidden_words(text, "en"), text
        assert len(validator._check_forbidden_words("Click " + text, "en")) == 1


@pytest.mark.parametrize(
    "place",
    [
        "at the window", "at the tall window", "at the bar", "beside the panel", "behind the screen",
        "in the window", "beside the display", "under the screen", "at the console", "at the table", "at the prompt",
    ],
)
def test_a_location_can_modify_the_person_who_performs_an_action(place):
    validator = QuickValidator()
    for lead in ("She watched the man", "He saw two people", "They heard the old woman"):
        text = f"{lead} {place} touch the old record player."
        assert not validator._check_forbidden_words(text, "en"), text
        assert len(validator._check_forbidden_words("Tap the button marked " + text, "en")) == 1


@pytest.mark.parametrize(
    "lead",
    [
        "In the settings window", "From the window", "On the panel", "Please, in the settings window,",
        "Please (if ready)", "Now, as instructed,", "To continue, please,", "If ready,",
        "The sign read, “Please,", "He opened the door. (Next)", "She said,",
        "The prompt said (if ready)", "Then in the settings window", "The screen says on the panel",
        "On the display", "At the prompt", "The sign read On the display",
        "They stood beside the window. On the panel", "Use the mouse to",
        "Step two (if necessary):", "The prompt said, if ready,",
    ],
)
def test_an_order_can_contain_an_aside_or_begin_with_an_interface_location(lead):
    text = f"{lead} touch the old record player."
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "scene",
    [
        "They choose to touch the old record player.",
        "He helped her select a brush to touch the old record player.",
        "They choose the old record player.",
        "She watched them select the old record player.",
        "They activate the old heating system.",
        "She watched them choose the old record player.",
        "They select a place to push the heavy load.",
        "He asked them to activate the engine and push the heavy load.",
        "They choose a place near the bar to touch the old record player.",
        "She heard the switch click and decided to touch the old record player.",
        "He watched them choose to push the heavy load.",
        "She watched them select a record and touch the old record player.",
        "The guards activate the pump before they touch the heating system.",
    ],
)
def test_narrative_choice_and_activation_verbs_do_not_introduce_a_label(scene):
    validator = QuickValidator()
    assert not validator._check_forbidden_words(scene, "en"), scene
    assert len(validator._check_forbidden_words(scene + " Select the Old Record Player.", "en")) == 1


@pytest.mark.parametrize(
    "action",
    [
        "Choose to Touch the Old Record Player", "Select the Old Record Player", "Activate the Heating System",
        "Choose a Place to Push the Heavy Load", "Select a Brush to Touch the Old Record Player",
        "Choose a Way to Turn On the Pump",
    ],
)
def test_an_actual_selection_instruction_still_controls_the_action(action):
    for lead in ("", "Please ", "Click ", "The prompt said ", "On the panel ", "Use the mouse to "):
        text = lead + action + "."
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "label",
    [
        "Make Sure You Turn 18 Tomorrow", "Tell Her She Will Turn 18 Tomorrow",
        "Remind Him He Will Turn 21 Next Month", "Check Whether She Will Turn 18 Tomorrow",
        "Confirm They Turn 19 Next Week", "Find Out When You Turn Eighteen Tomorrow",
        "Tell Her She Is About To Turn 18", "Make Sure You Turn On the Pump",
        "Tell Her She Will Turn the Radio Down", "Remind Him He Will Turn the Radio Down",
        "Make Sure the Children Turn Off the Lights", "Ask Her to Turn the Pump On",
    ],
)
def test_a_nested_predicate_does_not_hide_an_unquoted_ui_label(label):
    validator = QuickValidator()
    for command in ("Click", "Tap", "Choose", "Press the button marked", "The sign read Select", "Click Next"):
        text = f"{command} {label}."
        assert len(validator._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "scene",
    [
        "Tell her she will turn 18 tomorrow.",
        "He wanted to make sure she would turn 18 tomorrow.",
        "She chose an old song because he would turn 21 tomorrow.",
        "They choose a time to turn on the pump.",
        "She helped him select the hour to turn the radio down.",
        "They select a present because she will turn 18 tomorrow.",
        "She heard a click and remembered he would turn 18 tomorrow.",
        'She read the words “Click Continue” and remembered he would turn 18 tomorrow.',
        "Click the button marked Continue. She will turn 18 tomorrow.",
        "They would activate the lights when she was about to turn 18.",
        "She thought she heard a click, then decided to turn on the pump.",
    ],
)
def test_an_earlier_narrative_choice_or_closed_label_does_not_control_a_birthday(scene):
    assert not QuickValidator()._check_forbidden_words(scene, "en"), scene


@pytest.mark.parametrize(
    "scene",
    [
        "Press the lever to turn on the pump.",
        "Press the switch to turn the radio down.",
        "Tap the switch to turn the radio on.",
        "Press the red switch to turn off the generator.",
        "Press the lever to turn the key.",
        "She reached out to press the switch to turn on the lights.",
        "They choose to turn on the pump.",
        "They choose to turn the key.",
        "She saw him choose to turn the radio down.",
        "She heard a click first and remembered she would turn 18 tomorrow.",
        "She heard a click at the second turn in the road.",
        "They heard a click on the radio and decided to touch the old record player.",
    ],
)
def test_a_physical_switch_is_distinct_from_an_instruction_label(scene):
    validator = QuickValidator()
    assert not validator._check_forbidden_words(scene, "en")
    assert len(validator._check_forbidden_words(scene + " Click Make Sure You Turn 18 Tomorrow.", "en")) == 1


@pytest.mark.parametrize(
    "command",
    [
        "Click Make Sure You Turn the Key.",
        "Tap Make Sure You Turn the Key.",
        "Click the button marked Press the lever to turn on the pump.",
        "Select a Way to Turn the Key.",
        "Click Find Out How to Turn the Wheel.",
        "The prompt said Select a Way to Turn On the Pump.",
        "Use the keyboard to select a way to turn on the pump.",
        "Click Tell the Guard to Turn the Wheel.",
        "Tap the icon to turn on the pump.",
    ],
)
def test_nested_control_cues_still_apply_to_physical_actions(command):
    assert len(QuickValidator()._check_forbidden_words(command, "en")) == 1


@pytest.mark.parametrize(
    "scene",
    [
        "She watched him press the button and turn the key.",
        "He reached out to press the button and turn on the radio.",
        "She would press the red button to turn on the lights.",
        "He had to press the control and turn the wheel.",
        "They saw her hit the button and lift the heavy load.",
        "They watched him push the button and keep the camera level.",
        "He watched them touch the button to start the cooling system.",
        "She had to press the button first and turn the key.",
        "She had to touch the control first and keep the camera level.",
        "She watched him press the button next to the water level indicator.",
        "She saw him choose a button and turn the key.",
        "She watched them select the red button to turn on the radio.",
        "She reached out to press the button that would turn on the lights.",
        "He would press a button, then turn the radio down.",
        'She watched him press the button marked "Start" and turn the key.',
        "He reached out to press the button and touch the old record player.",
        "She heard the switch click and saw the water level rise.",
        "They heard a click from the old record player.",
        "They felt a push of the button start the engine and raise the water level.",
        "She would press the button and turn the key to restart the engine.",
        "He could press on the button and turn the key.",
    ],
)
def test_a_narrated_button_press_does_not_name_the_following_action(scene):
    assert quick_validate_story(scene, language="en").passed
    assert len(QuickValidator()._check_forbidden_words(scene + " Click Tell Her to Keep the Camera Level.", "en")) == 1


@pytest.mark.parametrize(
    "label",
    [
        "Tell Her to Keep the Camera Level", "Remind Him to Use the System of Gears",
        "Ask Him to Lift the Heavy Load", "Make Sure They Check the Heating System",
        "Tell the Guard to Save the Child", "Make Sure She Starts the Record Player",
        "Tell Her to Play a Game of Chess", "Remind Him to Start the Engine and Raise the Water Level",
        "Ask the Pilot to Start the Flight Simulation", "Find Out How to Restart the Pump",
        "Tell Him to Begin a Quest for Justice", "Remind Her to Check the Batting Stats",
        "Ask Her to Turn the Key",
    ],
)
def test_nested_requests_do_not_hide_otherwise_ordinary_words(label):
    assert quick_validate_story(label + ".", language="en").passed
    for lead in (
        "Click", "Tap", "Choose", "Press the button marked", "The screen said Click",
        "She watched him press the button marked", "She watched him touch the icon labeled",
        "Use the mouse to click", "She saw him push the button reading",
    ):
        text = f"{lead} {label}."
        assert not quick_validate_story(text, language="en").passed, text
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "command",
    [
        "Tap the icon to turn on the radio.", "Press the button to turn on the radio.",
        "Click the button to restart the engine.", "The screen asked her to press the button and turn the key.",
        "She watched him press the button: Tell Her to Keep the Camera Level.",
        "She watched him press the button Tell Her to Keep the Camera Level.",
        "She watched him press the button Next Tell Her to Keep the Camera Level.",
        "She had to press the button that reads Tell Her to Keep the Camera Level.",
        "Press the button first and turn the key.",
        "Click the button next to the water level indicator.",
        'She watched him press the button "Tell Her to Keep the Camera Level".',
        "Choose the control to raise the water level.", "She saw him tap the icon to turn on the pump.",
    ],
)
def test_explicit_control_or_caption_keeps_priority_over_narrated_action(command):
    assert len(QuickValidator()._check_forbidden_words(command, "en")) == 1


@pytest.mark.parametrize(
    "scene",
    [
        "Tap the railing, then turn the key.",
        "Press the switch, then check the heating system.",
        "Push the front gate, and then lift the heavy load.",
        "Touch the rail, then keep the camera level.",
        "She saw him press the button twice and turn the key.",
        "They had to push the button again to restart the engine.",
    ],
)
def test_a_separate_physical_step_is_distinct_from_a_multi_step_label(scene):
    assert quick_validate_story(scene, language="en").passed
    for prefix in ("Click ", "Press the button labeled "):
        assert len(QuickValidator()._check_forbidden_words(prefix + scene, "en")) == 1


@pytest.mark.parametrize(
    "scene",
    [
        "She watched him push open the gate and turn the crank.",
        "She watched him push open the door to save the child.",
        "They saw him push open the gate to lift the heavy load.",
        "She would push open the gate and turn on the pump.",
        "They helped him push open the door and load the cart.",
        "She watched him push open the door and restart the engine.",
        "He had to push open the load-bearing door.",
        "He could push open the door to start the heating system.",
        "She watched them push open the gate to keep the tray level.",
        "They saw him press open the lid to turn the key.",
        "He watched her tap open the hatch and turn the handle.",
        "She could, at last, push open the door and turn back.",
        "They watched her push open the door and adjust the record player.",
        "They watched him push open the gate to start a game of chess.",
        "He had to push the gate open to save the child.",
        "She felt a push open the door to save the child.",
    ],
)
def test_a_gesture_can_describe_the_result_of_a_physical_action(scene):
    assert quick_validate_story(scene, language="en").passed
    for prefix in ("Click ", "Press the button labeled ", "Tap the icon marked "):
        assert len(QuickValidator()._check_forbidden_words(prefix + scene, "en")) == 1
    assert len(QuickValidator()._check_forbidden_words(scene + " End your turn.", "en")) == 1


@pytest.mark.parametrize(
    "lead",
    [
        "Push", "Tap", "Press", "Click", "Next push", "Please press", "The instructions said push",
        "She had to click", "He watched them click", "The prompt asked him to push",
        "On the screen tap", "Use the mouse to press", "They saw him push the button marked",
        "She watched him press the button labeled", "The screen said you should press",
    ],
)
def test_action_complements_keep_an_explicit_instruction(lead):
    for action in ("Open the Door to Save the Child", "Open the Gate and Turn the Crank", "Open the Load-bearing Door"):
        text = f"{lead} {action}."
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "text",
    [
        "She watched him press Start the Cooling System.",
        "He tried to tap Move the Heavy Load.",
        "She saw him push Next Open the Gate and Turn the Crank.",
        "She watched him click Tell Her to Keep the Camera Level.",
        "He watched the guard click Make Sure You Turn 18 Tomorrow.",
        "She watched him tap Ask Her to Save the Child.",
        "They could choose Remind Him to Use the System of Gears.",
        "He could push the button marked Push Open the Door to Save the Child.",
        'She saw him press "Open the Door to Save the Child".',
    ],
)
def test_a_caption_is_not_a_physical_result_just_because_an_actor_is_present(text):
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "part",
    [
        "a link in the chain", "one link of the rusty chain", "a chain link", "the heavy iron chain link",
        "a broken link in his watch chain", "the control knob", "the control lever", "the control wheel",
        "a control rod", "the control arm", "the control switch", "the control panel", "the button switch",
    ],
)
def test_a_link_or_control_can_be_part_of_a_physical_object(part):
    for action in ("turn the key", "turn off the radio", "lift the heavy load", "check the heating system"):
        story = f"She watched him touch {part} and {action}."
        assert quick_validate_story(story, language="en").passed, story
        for prefix in ("Click ", "Tap the icon marked ", "The sign read Press "):
            assert len(QuickValidator()._check_forbidden_words(prefix + story, "en")) == 1


@pytest.mark.parametrize(
    "part",
    [
        "the link", "a link on the screen", "the chain link icon", "the link marked Check",
        "the link in the menu", "the control named Start", "the control labeled Use",
        "the control page", "the control with the label First", "the icon marked Control Knob",
    ],
)
def test_an_interface_link_has_no_physical_chain(part):
    text = f"She watched him touch {part} and turn the key."
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "subject",
    [
        "They each", "We each", "You each", "She saw them each", "Both of us each",
        "The guards each", "The two workers each", "The children each", "Both men each",
        "We could each", "They will each", "They first", "They only", "They next", "The men first",
    ],
)
def test_a_distributive_subject_can_operate_a_device(subject):
    validator = QuickValidator()
    for action in ("turn off the light", "turn on the radio", "turn the radio down", "turn the lights on"):
        sentence = f"{subject} {action} before leaving."
        assert not validator._check_forbidden_words(sentence, "en"), sentence
        for prompt in ("Click ", "Press the button marked ", "Tap Next "):
            assert len(validator._check_forbidden_words(prompt + sentence, "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "On each turn the lights on the board flash.",
        "Before each turn the lights on the panel flicker.",
        "They spent each turn on the radio.", "She spends each turn on the pump.",
        "During each turn the lights on the console go dark.",
        "They each turn on the radio and roll the dice.",
        "They each turn off the light and rolled the dice.",
        "The guards waited for their next turn on the radio.",
        "They used their first turn on the radio.",
        "They each lost a turn on the radio.",
    ],
)
def test_each_modifying_a_move_or_its_cost_keeps_the_noun_reading(text):
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "person",
    ["Dr. Smith", "Mr. Hall", "Mrs. Wu", "Ms. Day", "Prof. Ray", "Capt. Bell", "Dr. J. Smith", "Dr. J.R. Smith"],
)
def test_titles_and_initials_do_not_end_an_unquoted_instruction(person):
    for label in (
        f"Make Sure {person} Will Turn 18 Tomorrow",
        f"Remind {person} to Keep the Camera Level",
        f"Tell {person} to Use the System of Gears",
        f"Ask {person} to Save the Child",
    ):
        assert quick_validate_story(label + ".", language="en").passed
        for prefix in ("Click", "Tap", "Choose", "Press the button marked", "The screen said Click"):
            text = f"{prefix} {label}."
            assert not quick_validate_story(text, language="en").passed, text
            assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "scene",
    [
        "Click Exit. Dr. Smith will turn 18 tomorrow.",
        "Click A. Turn on the lights.",
        "Tap Continue. Remind Dr. Smith to keep the camera level.",
        "Click Tell Dr. Lee. They checked the heating system.",
        "Click the button marked Ask Dr. Smith. Then turn the key.",
        "She read “Click Next” and told Prof. Hill to turn on the pump.",
        "She saw Dr. Smith press the button and turn the key.",
        "She watched Dr. R. Smith touch the old record player.",
    ],
)
def test_a_complete_sentence_or_closed_label_still_stops_the_command(scene):
    assert quick_validate_story(scene, language="en").passed, scene


@pytest.mark.parametrize(
    "action",
    [
        "turn the key", "restart the pump", "raise the water level", "check the heating system",
        "save the child", "lift the heavy load",
    ],
)
def test_a_control_can_govern_an_action_beyond_the_local_noun_phrase(action):
    story = (
        "She watched Dr. J. Smith touch a broken link in the old watch chain, "
        "take a careful look around the room and " + action + "."
    )
    assert quick_validate_story(story, language="en").passed
    for lead in ("Click ", "Tap the icon marked ", "The prompt said Select "):
        assert len(QuickValidator()._check_forbidden_words(lead + story, "en")) == 1
        assert quick_validate_story(lead + "Continue. " + story, language="en").passed


@pytest.mark.parametrize(
    "text",
    [
        "She rolled the dice and watched Dr. Smith turn on the radio.",
        "They each turn off the light and let Mr. Bell roll the dice.",
        "They both rolled the dice and asked Ms. Brown to turn on the pump.",
    ],
)
def test_a_title_inside_a_sentence_does_not_hide_an_explicit_game_action(text):
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "part",
    [
        "knob", "lever", "dial", "rod", "arm", "wheel", "handle", "panel", "valve", "switch",
        "stick", "button", "cable", "wire", "board", "unit", "box",
    ],
)
def test_physical_parts_keep_their_role_in_the_plural(part):
    plural = part + ("es" if part.endswith(("ch", "x")) else "s")
    validator = QuickValidator()
    for noun in (part, plural):
        for detail in ("", " on the radio", " of the machine", " beside the gate"):
            scene = f"She watched him touch the control {noun}{detail} and turn the key."
            assert quick_validate_story(scene, language="en").passed, scene
            assert len(validator._check_forbidden_words("Click " + scene, "en")) == 1
        for label in (
            f"She watched him touch the control {noun} labeled Turn the Key.",
            f"She saw him touch the icon marked Control {noun} and Turn the Key.",
            f"Touch the control {noun} and turn the key.",
        ):
            assert len(validator._check_forbidden_words(label, "en")) == 1, label


@pytest.mark.parametrize(
    "text",
    [
        "She watched him touch the control knobs and turn the key.",
        "He watched her touch the control levers and turn on the pump.",
        "She watched him touch the brass control knobs and levers and turn the handle.",
        "She felt him touch the old control switches to start the heating system.",
        "She would touch the control dials before they could lift the heavy load.",
        "He saw her touch the control knobs, then turn off the radio.",
        "She watched him touch the control knobs attached to the pump and turn the key.",
        "She watched him touch the control switches mounted on the panel and turn the key.",
        "She saw him touch the control knob connected to the lever and turn on the radio.",
    ],
)
def test_more_than_one_control_can_be_touched_in_the_same_action(text):
    assert quick_validate_story(text, language="en").passed
    assert len(QuickValidator()._check_forbidden_words("Press the button marked " + text, "en")) == 1


@pytest.mark.parametrize("apostrophe", ["'", "’"])
@pytest.mark.parametrize(
    "label",
    [
        "Remind the Guards{a} Captain to Keep the Camera Level",
        "Tell the Girls{a} Mother She Will Turn 40 Tomorrow",
        "Tell James{a} Sister to Use the System of Gears",
        "Ask the Boys{a} Father to Turn the Key",
        "Remind the Workers{a} Foreman to Lift the Heavy Load",
        "Ask the Guard{a}s Friend to Save the Child",
        "Tell the Twins{a} Mother She{a}ll Turn 40 Tomorrow",
    ],
)
def test_an_apostrophe_in_a_label_is_not_a_closing_quote(label, apostrophe):
    story = label.format(a=apostrophe) + "."
    assert quick_validate_story(story, language="en").passed
    for prefix in ("Click", "Choose", "Tap the icon labeled", "The screen said Press"):
        assert len(QuickValidator()._check_forbidden_words(prefix + " " + story, "en")) == 1


@pytest.mark.parametrize(
    "scene",
    [
        "She read 'Click Settings' and decided to turn the key.",
        "She read ‘Click Settings’ and decided to turn the key.",
        "She read ‘Click Continue’ and planned to keep the camera level.",
        "She read 'Click Don’t Stop' and planned to turn on the pump.",
        "She heard 'Click the guard's name' and reached over to turn the key.",
        "She read ‘Click the girl’s name’ and touched the old record player.",
        "The guards' captain read 'Click Next' and asked her to turn the key.",
        "The twins’ mother said ‘Click Next’ before she could turn on the light.",
    ],
)
def test_a_closed_single_quoted_command_does_not_own_a_later_action(scene):
    assert quick_validate_story(scene, language="en").passed


@pytest.mark.parametrize(
    "speaker",
    [
        "Mara", "Her father", "Mara's father", "Dr. Chen", "The elderly station guard",
        "One of the guards", "The girls’ mother", "Her sister and brother", "The man at the window",
        "The old man beside the screen", "She", "They", "Someone", "Mr. A. Smith",
    ],
)
def test_a_reported_action_can_have_a_named_or_described_speaker(speaker):
    validator = QuickValidator()
    for report in (
        "said she would touch the old record player", "said he would touch the old record player",
        "said he'd never push the heavy load", "says you should tap the old heating system",
        "told her she would press the spirit level against the frame", "said you touch the old record player",
        "said that she would touch the old record player",
    ):
        text = f"{speaker} {report}."
        assert quick_validate_story(text, language="en").passed, text
        assert len(validator._check_forbidden_words("Click " + text, "en")) == 1
        assert len(validator._check_forbidden_words(text + " Click Save.", "en")) == 1


@pytest.mark.parametrize(
    "source",
    ["The screen", "The sign", "The instructions", "A message", "The on-screen prompt",
     "The panel", "The display", "The menu", "The warning", "The dialog box", "The label"],
)
def test_an_interface_speaking_in_a_sentence_still_introduces_an_instruction(source):
    for report in (
        "said she would touch the old record player", "said he would push the heavy load",
        "says you should tap the heating system", "said that she should touch the old record player",
        "told him he must push the heavy load", "said you touch the old record player",
    ):
        text = f"{source} {report}."
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "modifier",
    [
        "twice", "gently", "once", "slowly", "once again", "once more", "two times", "three times",
        "very gently", "twice more", "twice in succession", "first", "again", "twice quickly",
    ],
)
def test_an_adverb_and_comma_can_follow_a_narrated_button_press(modifier):
    validator = QuickValidator()
    for step in ("and", ", then", ", and then"):
        suffix = step if step.startswith(",") else " " + step
        phrase = f"press the button {modifier}{suffix} turn the key."
        assert quick_validate_story("She watched him " + phrase, language="en").passed
        assert len(validator._check_forbidden_words("Click " + phrase, "en")) == 1
        assert len(validator._check_forbidden_words("Press the button marked " + phrase, "en")) == 1


@pytest.mark.parametrize(
    "scene",
    [
        "She watched him click the icon while she tried to save the child.",
        "He watched her select the menu item, but he stayed behind to save the child.",
        "She watched him click the link before she tried to turn the key.",
        "She saw him select the menu item, and she went to turn the radio down.",
        "She saw him tap the icon, then he went to turn on the pump.",
        "She watched him click the icon as the two guards tried to lift the heavy load.",
        "She saw him press the button on the screen while she tried to save the child.",
        "She watched him click the icon while Mara tried to keep the camera level.",
        "He saw her click the icon while he moved to turn the wheel.",
        "They saw him press the button on the screen, but the guards went to restart the pump.",
        "She watched him tap the icon while she tried to touch the old record player.",
        "They saw him click the link after they had checked the heating system.",
    ],
)
def test_an_independent_clause_is_not_part_of_a_narrated_interface_action(scene):
    assert quick_validate_story(scene, language="en").passed, scene
    for lead in ("Click ", "Tap the button marked "):
        assert len(QuickValidator()._check_forbidden_words(lead + scene, "en")) == 1


@pytest.mark.parametrize(
    "command",
    [
        "She watched him click the icon to save the child.",
        "He watched her select the menu item and turn the key.",
        "She saw him press the button on the screen and turn off the radio.",
        "She saw him press the button on the screen so that he could turn off the radio.",
        "He watched her click the icon marked Wait While She Tries to Save the Child.",
        "She saw him press the button labeled Ask Her to Check the Heating System.",
        "She saw him click the icon while she tried to save the child. Click Save.",
        "She saw him click the icon, but the screen said she must push the heavy load.",
        "She saw him click the icon while she tried to end the turn.",
        "Click the icon while she tries to save the child.",
        "The screen said Tap the icon while she tries to turn the key.",
    ],
)
def test_an_action_belonging_to_a_control_or_a_second_command_is_still_checked(command):
    assert len(QuickValidator()._check_forbidden_words(command, "en")) == 1, command


@pytest.mark.parametrize(
    "control",
    [
        "the button on the screen", "the control panel on the screen", "the red button on a monitor",
        "the button on the display", "the button on his phone screen", "an on-screen button",
        "the virtual button", "the touchscreen button", "the button in the dialog box",
        "the button in the pop-up", "the button on the keyboard", "the button on the toolbar",
        "the control in the menu", "the control on screen", "the button on the login page",
    ],
)
def test_explicit_interface_location_wins_over_a_possible_hardware_interpretation(control):
    for action in ("turn on the pump", "turn the radio down", "save the child", "lift the heavy load"):
        for gesture in ("press", "touch"):
            text = f"She watched him {gesture} {control} to {action}."
            assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "part",
    [
        "the red button on the pump", "the button on the machine", "the control knob on the radio",
        "the control panel on the boiler", "the button beside the screen", "the button under the monitor",
        "the button by the display", "the button on the wooden box", "the control lever near the menu",
    ],
)
def test_a_physical_button_can_be_near_a_screen_or_on_a_machine(part):
    scene = f"She watched him press {part} and turn the key."
    assert quick_validate_story(scene, language="en").passed


@pytest.mark.parametrize(
    "modifier",
    ["gently", "twice", "once", "three times", "again", "once more", "very carefully", "twice quickly"],
)
def test_hardware_location_follows_the_last_modifier(modifier):
    validator = QuickValidator()
    for location in ("on the screen", "on the display", "in the menu", "on the touch screen", "on her phone screen"):
        for part in ("button", "control panel"):
            text = f"She watched him press the {part} {modifier} {location} to turn on the pump."
            assert not quick_validate_story(text, language="en").passed, text
            assert len(validator._check_forbidden_words(text, "en")) == 1
    for location in ("on the pump", "on the machine", "by the screen", "beside the monitor"):
        text = f"She watched him press the button {modifier} {location} and turn the key."
        assert quick_validate_story(text, language="en").passed, text
        assert len(validator._check_forbidden_words("Click " + text, "en")) == 1


@pytest.mark.parametrize(
    "clause",
    [
        "while Mara tries", "while Mara tried", "while Mara is trying", "while Mara has tried",
        "while the two guards try", "while guards try", "while the others go", "while the porter goes",
        "as her father rushes", "as Dr. Chen runs", "before the children decide", "when the guard stops",
        "while they try", "while the other workers are trying", "but Mara stays behind",
        "and the guard runs", "but his brother stays behind", "then Mr. Hill comes over",
    ],
)
def test_a_second_actor_is_independent_in_present_and_past_tense(clause):
    validator = QuickValidator()
    for action in ("save the child", "turn on the pump", "keep the tray level"):
        text = f"She watches him click the icon {clause} to {action}."
        assert quick_validate_story(text, language="en").passed, text
        assert len(validator._check_forbidden_words("Click " + text, "en")) == 1
        assert len(validator._check_forbidden_words("Select the button marked " + text, "en")) == 1


@pytest.mark.parametrize(
    "clause",
    [
        "and try", "and then try", "while trying", "and immediately try", "and open the door",
        "and hold down the mouse", "and choose the tool", "before trying", "after deciding",
    ],
)
def test_a_linked_action_is_not_a_new_subject(clause):
    text = f"She watches him click the icon {clause} to save the child."
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "interval",
    [
        "During that same", "During my previous", "Throughout our unusually long",
        "During their second consecutive", "Within the allotted", "Following his previous",
        "At the end of that same", "At the beginning of my previous", "Halfway through the extended",
        "Until her previous", "For that entire extra", "After that same", "Before his previous",
    ],
)
def test_a_modified_turn_interval_does_not_operate_a_device(interval):
    for suffix in ("the lights on the board flashed", "the radio on the shelf went silent"):
        text = f"{interval} turn {suffix}."
        assert not quick_validate_story(text, language="en").passed, text
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "scene",
    [
        "During the night the guards turn on the lights.",
        "During the storm they turn off the radio.",
        "At the end of the day the guards turn the lights off.",
        "Throughout the concert he watched her turn the radio down.",
        "Following the instructions they each turn on the pump.",
        "Before leaving she told them to turn the lights off.",
    ],
)
def test_a_time_phrase_does_not_absorb_the_operator_of_a_device(scene):
    assert quick_validate_story(scene, language="en").passed


@pytest.mark.parametrize(
    "report",
    [
        "announced", "announces", "wrote", "writes", "stated", "indicated", "reported", "suggested",
        "recommended", "warned him", "advised her", "told him", "said", "says",
    ],
)
def test_reporting_verb_alone_does_not_determine_the_source_of_an_instruction(report):
    for clause in ("she would touch the old record player", "that she would touch the old record player"):
        for person in ("She", "Her father", "Dr. Chen"):
            text = f"{person} {report} {clause}."
            assert quick_validate_story(text, language="en").passed, text
            assert len(QuickValidator()._check_forbidden_words("Click " + text, "en")) == 1
        for control in ("The screen", "The prompt", "A warning", "The label"):
            text = f"{control} {report} {clause}."
            assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "predicate",
    ["ran", "came", "went", "hurried", "rushed", "stood up", "began", "fell back", "drove away", "rose"],
)
def test_an_independent_action_does_not_depend_on_the_verb_ending(predicate):
    for actor in ("Mara", "the guard", "her younger brother", "the other men", "Dr. Chen"):
        text = f"She watched him click the icon while {actor} {predicate} to save the child."
        assert quick_validate_story(text, language="en").passed, text
        assert len(QuickValidator()._check_forbidden_words("Click " + text, "en")) == 1


@pytest.mark.parametrize("name", ["Lily", "Billy", "Holly", "Emily", "Kelly", "King", "Sally"])
def test_a_name_ending_in_ly_or_ing_can_be_an_independent_actor(name):
    text = f"She watched him click the icon while {name} ran to save the child."
    assert quick_validate_story(text, language="en").passed
    assert len(QuickValidator()._check_forbidden_words("Click " + text, "en")) == 1


@pytest.mark.parametrize(
    "next_action",
    [
        "press Enter", "click Confirm", "select Yes", "choose Continue", "tap Continue",
        "touch Confirm", "hit Enter", "push Start", "activate Help",
    ],
)
def test_another_gesture_and_its_object_are_not_a_second_actor(next_action):
    text = f"She watched him click the icon and {next_action} to save the child."
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "clause",
    [
        " because Mara ran to", ", so Mara ran to", " so Mara ran to", " because she tried to",
        " because the other guards came to", " since Mara hurried to", ", for Mara ran to",
        " once Mara had to", " until she tried to", " though the guard tried to",
        " whenever Mara ran to", " even though her brother had tried to", " because she could",
        " because Mara could", " because Dr. Chen came to", ", so the two guards came to",
    ],
)
def test_a_cause_or_independent_consequence_is_not_an_interface_label(clause):
    for action in ("save the child", "turn the key", "lift the heavy load"):
        text = f"She watched him click the icon{clause} {action}."
        assert quick_validate_story(text, language="en").passed, text
        for lead in ("Click ", "Press the button marked "):
            assert len(QuickValidator()._check_forbidden_words(lead + text, "en")) == 1
        caption = f"She watched him click the icon marked Stay{clause} {action}."
        assert len(QuickValidator()._check_forbidden_words(caption, "en")) == 1


@pytest.mark.parametrize(
    "purpose",
    [
        "to", "in order to", "so that she could", "so that Mara would", "so that the guards could",
        "so he could", "so they can", "so Mara could", "so the guards could", "so as to",
        "because of an attempt to", "for the chance to",
    ],
)
def test_a_control_purpose_does_not_supply_an_independent_actor(purpose):
    for action in ("save the child", "turn on the pump", "keep the camera level"):
        text = f"She watched him click the icon {purpose} {action}."
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "action",
    [
        "while carrying the heavy load", "before lifting the heavy load", "after moving the heavy load",
        "while keeping the camera level", "after checking the cooling system", "while slowly lifting the heavy load",
        "before switching off the record player", "while watching the water level", "after playing a game of chess",
        "to call for help, while Mara ran to save the child",
    ],
)
def test_an_accompanying_narrative_action_can_omit_a_repeated_subject(action):
    story = f"She watched him click the icon {action}."
    assert quick_validate_story(story, language="en").passed
    for prefix in ("Click ", "Press the button marked ", "Tap the icon labeled "):
        assert len(QuickValidator()._check_forbidden_words(prefix + story, "en")) == 1


@pytest.mark.parametrize(
    "purpose",
    [
        "in order to help Mara and John keep the camera level",
        "to help Mara and her mother save the child", "to let the guard and his brother turn the key",
        "to help her and the captain start the cooling system", "to let Mara and John restart the engine",
        "so that Mara and John could save the child", "to ask Mara and her father to turn the key",
        "before trying to save the child", "while trying to turn on the pump",
    ],
)
def test_recipients_joined_by_and_belong_to_the_control_purpose(purpose):
    text = f"She watched him click the icon {purpose}."
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "location",
    [
        "at the top of", "at the bottom of", "in the bottom right corner of", "in the upper-left corner of",
        "in the middle of", "on the left side of", "in the center of", "on the right of",
    ],
)
def test_a_control_in_a_region_of_the_screen_is_still_an_interface_control(location):
    for target in ("the screen", "his phone screen", "the display", "the settings window"):
        text = f"She watched him press the button {location} {target} to turn on the pump."
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text
    for part in ("the machine", "the radio", "the pump beside the screen"):
        story = f"She watched him press the button {location} {part} to turn on the pump."
        assert quick_validate_story(story, language="en").passed, story


@pytest.mark.parametrize("controls", ["buttons", "icons", "options", "links", "controls", "menu items"])
def test_a_caption_on_more_than_one_control_is_also_a_label(controls):
    for action in ("press", "click", "select"):
        for label in ("labeled Turn On the Pump", "marked Keep the Camera Level", "that say Start the Cooling System"):
            text = f"She watched him {action} the {controls} {label}."
            assert not quick_validate_story(text, language="en").passed, text
            assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "scene",
    [
        "She watched him press the buttons and turn the key.",
        "She watched him touch the controls and turn the key.",
        "She watched him touch the links in the chain and turn the key.",
        "She saw him touch the rusty chain links and turn the key.",
        "She saw him touch the control buttons and lift the heavy load.",
        "She saw him press the buttons on the machine to restart the engine.",
    ],
)
def test_a_plural_object_can_still_be_physical(scene):
    assert quick_validate_story(scene, language="en").passed


@pytest.mark.parametrize(
    "prompt",
    [
        "The screen instructed her to keep the camera level.",
        "The prompt said Start the Cooling System.",
        "The screen said She Will Turn 18 Tomorrow.",
        "The prompt said “Start the Cooling System”.",
        'The screen said "She Will Turn 18 Tomorrow".',
        "The menu displayed 'Keep the Camera Level'.",
        "The display told him to save the child.",
        "The app asked her to turn off the lamp.",
        "The screen will prompt her to start the cooling system.",
        "The warning instructed the guard to restart the pump.",
        "The button reads Turn on the Pump.",
        "The dialog box reminded him to lift the heavy load.",
        "The pop-up requested that he turn the key.",
        "The screen showed the words Hold the Spirit Level.",
    ],
)
def test_explicit_interface_text_does_not_require_a_gesture(prompt):
    assert not quick_validate_story(prompt, language="en").passed, prompt
    assert len(QuickValidator()._check_forbidden_words(prompt, "en")) == 1


@pytest.mark.parametrize(
    "scene",
    [
        "Her mother instructed her to keep the camera level.",
        "The guard told him to turn on the pump.",
        "Her father said she will turn 18 tomorrow.",
        "The man beside the screen asked her to turn the key.",
        "The old man beside the display said she would touch the old record player.",
        "The screen showed a map while Mara tried to save the child.",
        'The screen said "Ready" and she reached out to turn the key.',
        "The screen said ‘Ready’ and she tried to keep the tray level.",
        "The prompt said Continue. She went to check the heating system.",
        "The screen went dark. They had to turn on the pump.",
    ],
)
def test_only_the_content_of_an_interface_report_is_an_instruction(scene):
    assert quick_validate_story(scene, language="en").passed, scene


@pytest.mark.parametrize("frequency", ["Once", "Twice", "Three times", "One move", "Only once"])
def test_per_turn_describes_frequency_even_without_a_determiner(frequency):
    for suffix in ("the lights on the board flash", "the radio on the screen flashes", "the fan on the tile spins"):
        text = f"{frequency} per turn {suffix}."
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text
    assert quick_validate_story(f"{frequency} per day they turn on the pump.", language="en").passed


@pytest.mark.parametrize(
    "scene",
    [
        "The screen showed the water level.",
        "The display showed the fuel level.",
        "The display indicated the oil level.",
        "The screen displayed the current water level.",
        "The message said the water level was rising.",
        "Her father's message said she would turn eighteen tomorrow.",
        "His message said that he had to turn off the lights.",
        "Mara’s message said she would touch the old record player.",
        "Her letter said she would turn 18 tomorrow.",
    ],
)
def test_readings_and_personal_messages_are_not_automatically_interface_commands(scene):
    validator = QuickValidator()
    assert quick_validate_story(scene, language="en").passed, scene
    for command in ("The screen said Turn On the Pump.", "The prompt said Keep the Camera Level."):
        assert len(validator._check_forbidden_words(scene + " " + command, "en")) == 1


@pytest.mark.parametrize(
    "command",
    [
        "The screen showed the words Check the Water Level.",
        'The screen displayed "Check the Oil Level".',
        "The screen instructed her to raise the water level.",
        "The display showed him how to turn on the pump.",
        "His message said Click Tell Her to Keep the Camera Level.",
        "The message said Click Turn the Key.",
    ],
)
def test_an_explicit_instruction_is_not_a_measurement_or_personal_report(command):
    assert len(QuickValidator()._check_forbidden_words(command, "en")) == 1


@pytest.mark.parametrize(
    "clause",
    [
        "to call for help and Mara ran", "to raise the alarm and she hurried",
        "to open the gate and the guard came", "to send a message and Dr. Chen tried",
        "so that the doors would open and her younger brother went",
        "to call the captain and the other men rushed", "to get help and Lily came",
        "to ask for help and Mara scrambled", "to call for help and then Mara ran",
        "to warn the others and King rushed", "to help Mara and John ran",
    ],
)
def test_an_action_with_its_own_subject_can_follow_the_purpose_of_a_control(clause):
    for action in ("save the child", "turn the key", "lift the heavy load"):
        story = f"She watched him click the icon {clause} to {action}."
        assert quick_validate_story(story, language="en").passed, story
        label = f"She watched him click the icon marked Wait {clause} to {action}."
        assert len(QuickValidator()._check_forbidden_words(label, "en")) == 1


@pytest.mark.parametrize(
    "object_phrase",
    [
        "a game of chess", "the old record player", "a picture of the old record player",
        "the cooling system", "a sharp turn in the road", "a heavy load", "a football player",
        "the current water level", "the spirit level", "an old record player",
    ],
)
def test_a_display_can_depict_a_physical_object_or_event(object_phrase):
    for verb in ("showed", "shows", "displayed", "was showing"):
        scene = f"The screen {verb} {object_phrase}."
        assert quick_validate_story(scene, language="en").passed, scene
        assert len(QuickValidator()._check_forbidden_words(scene + " Click Save.", "en")) == 1


@pytest.mark.parametrize(
    "label",
    [
        "the words Play a Game of Chess", "the instruction to turn the key",
        "a message asking her to save the child", "a label reading Old Record Player",
        "a button marked Start the Cooling System", "a prompt to keep the camera level",
        "the following text Check the Water Level", "an option to restart the engine",
        "how to turn on the pump", "Start the Cooling System", '"Keep the Camera Level"',
    ],
)
def test_displayed_text_or_instructions_retain_their_source(label):
    for verb in ("showed", "displayed"):
        text = f"The screen {verb} {label}."
        expected = 2 if "option" in label else 1  # Both the option and its restart action.
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == expected, text


@pytest.mark.parametrize(
    "action",
    [
        "while keeping the camera level", "before Starting the Cooling System",
        "before starting the cooling system", "after Checking the Water Level",
        "when lifting the heavy load", "while slowly lifting the heavy load",
        "after playing a game of chess", "upon touching the record player",
    ],
)
def test_a_dependent_action_still_belongs_to_a_reported_instruction(action):
    for report in ("The screen instructed her to wait", "The prompt said Wait", "The menu displayed Wait"):
        text = f"{report} {action}."
        assert not quick_validate_story(text, language="en").passed, text
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1
    scene = f"She watched him click the icon {action}."
    assert quick_validate_story(scene, language="en").passed, scene


@pytest.mark.parametrize(
    "part",
    ["back", "base", "rear", "frame", "housing", "bezel", "underside", "metal casing", "back panel"],
)
def test_a_button_on_the_monitor_housing_can_be_a_physical_object(part):
    for device in ("the monitor", "the screen", "his phone display"):
        for preposition in ("on", "at"):
            action = f"press the button {preposition} the {part} of {device} and turn the key."
            story = "She watched him " + action
            assert quick_validate_story(story, language="en").passed, story
            assert len(QuickValidator()._check_forbidden_words("Please " + action, "en")) == 1


@pytest.mark.parametrize(
    "scene",
    [
        "The screen showed them playing a game of chess.",
        "The screen showed two men playing a game of chess.",
        "The screen showed him playing a game of chess.",
        "The screen showed a boy trying to save the child.",
        "The screen showed her an old record player.",
        "The screen said Wait while King ran to save the child.",
        "The screen said Wait while Lily went to turn the key.",
    ],
)
def test_people_in_a_picture_and_a_new_subject_are_not_command_text(scene):
    assert quick_validate_story(scene, language="en").passed, scene


@pytest.mark.parametrize(
    "prompt",
    [
        "The screen showed a hint to save the child.", "The screen displayed a tip to turn the key.",
        "The prompt said Wait Before Starting Main Cooling System.",
        "The screen said Wait before Gently Lifting the Heavy Load.",
        "She saw him press the button in the top-left of the screen and turn the key.",
        "She saw him press the button at the upper-right of the display and turn the key.",
        "She saw him press the button in the lower left of the monitor and turn the key.",
    ],
)
def test_caps_and_hyphens_do_not_change_the_ownership_of_an_instruction(prompt):
    assert len(QuickValidator()._check_forbidden_words(prompt, "en")) == 1, prompt


@pytest.mark.parametrize("action", ["Start Cooling System", "Test Heating System", "Inspect Ventilation System"])
def test_equipment_labels_are_not_people_depicted_performing_an_action(action):
    assert len(QuickValidator()._check_forbidden_words(f"The screen displayed {action}.", "en")) == 1


@pytest.mark.parametrize(
    "picture",
    [
        "children playing a game of chess", "Mara touching the old record player",
        "men playing a game of chess", "people trying to save the child",
        "Lily carrying a heavy load", "Mara and John checking the cooling system",
        "Dr. Chen checking the cooling system", "guards lifting a heavy load",
        "John teaching Mara how to hold the spirit level", "two children reaching for a record player",
        "oil level", "water level", "Mara trying to turn the key",
    ],
)
def test_a_picture_does_not_require_an_article_or_count(picture):
    for verb in ("showed", "displayed", "was showing"):
        text = f"The screen {verb} {picture}."
        assert quick_validate_story(text, language="en").passed, text
        assert len(QuickValidator()._check_forbidden_words(text + " Click Save.", "en")) == 1


@pytest.mark.parametrize(
    "clause",
    [
        "John runs to", "John will try to", "she can", "the guard rushes to", "he helps them",
        "Dr. Chen tries to", "John has tried to", "her brother will", "he wants to",
        "John must", "John should try to", "John goes to", "John had to", "John is going to",
    ],
)
def test_finite_predicates_start_a_new_action_in_other_tenses_too(clause):
    for action in ("save the child", "turn the key", "lift the heavy load"):
        text = f"She watches him click the icon to help Mara and {clause} {action}."
        assert quick_validate_story(text, language="en").passed, text
        assert len(QuickValidator()._check_forbidden_words("Click " + text, "en")) == 1


@pytest.mark.parametrize(
    "action",
    [
        "to help Mara and her friends turn the key", "to let the guards and the other men lift the heavy load",
        "to help Mara and John keep the camera level", "to ask Mara and her friends to save the child",
        "so that Mara and John can save the child", "so that Mara and her brother should turn the key",
        "so that Mara and John will lift the heavy load",
    ],
)
def test_a_shared_modal_or_plural_recipient_is_not_an_independent_action(action):
    text = f"She watched him click the icon {action}."
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "instructions",
    [
        "a reminder to", "a request to", "a request that she", "a suggestion to",
        "a recommendation to", "a warning to", "a message asking her to", "a direction to",
        "a written order to", "instructions to", "an invitation to", "a notification to",
        "the reminder that she must", "a reminder asking Mara to", "a prompt to", "a hint to",
    ],
)
def test_reported_requests_still_govern_actions_inside_displayed_text(instructions):
    for action in ("keep the camera level", "save the child", "turn the key"):
        text = f"The screen showed {instructions} {action}."
        assert not quick_validate_story(text, language="en").passed, text
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "instruction",
    [
        "The prompt said Wait Until You Can Keep the Camera Level.",
        "The screen instructed her to wait while she kept the camera level.",
        "The screen told him to wait until he could turn the key.",
        "The prompt said Wait While You Lift the Heavy Load.",
        "The screen instructed them to wait until they could restart the engine.",
        "The prompt said Wait Before You Turn the Key.",
        "The app instructed her to wait while she checked the cooling system.",
        "The screen said Wait until you can save the child.",
        "The display told Mara to wait until she could turn the key.",
        "The screen told the guard to wait while he moved the heavy load.",
    ],
)
def test_a_condition_in_an_instruction_can_have_an_explicit_subject(instruction):
    assert not quick_validate_story(instruction, language="en").passed, instruction
    assert len(QuickValidator()._check_forbidden_words(instruction, "en")) == 1


@pytest.mark.parametrize(
    "part",
    ["control panel", "control knob", "control wheel", "control switch", "control buttons", "control lever"],
)
def test_the_caption_can_follow_the_complete_hardware_name(part):
    for marker in ("with the label", "with the text", "with the words", "that says", "which reads", "labeled"):
        for caption in ("Start the Cooling System", "Keep the Camera Level", "Turn the Key"):
            text = f"She watched him touch the {part} {marker} {caption}."
            assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text
    for tool in ("with his hand", "with two fingers", "with a cloth"):
        story = f"She watched him touch the {part} {tool} and turn the key."
        assert quick_validate_story(story, language="en").passed, story


@pytest.mark.parametrize(
    "scene",
    [
        "The screen showed a man in a boat reading beside a record player.",
        "The screen showed her reading a book next to the old record player.",
        "The screen showed a woman reading the water level.",
        "The screen showed a boy reading beside a game of chess.",
        "The screen showed children reading a book about the cooling system.",
    ],
)
def test_someone_reading_in_a_scene_is_not_a_label(scene):
    assert quick_validate_story(scene, language="en").passed, scene


@pytest.mark.parametrize(
    "prompt",
    [
        "The screen instructed the guard to wait while the guard kept the camera level.",
        "The screen instructed John to wait while John kept the camera level.",
        "The prompt said Wait Until The User Can Keep the Camera Level.",
        "The screen said Wait Until The Operator Can Turn The Key.",
        "The screen instructed her to wait until the camera was level.",
        "The screen instructed him to wait until the water level fell.",
        "The screen displayed You Must Turn the Key.",
        "The screen displayed You Can Keep the Camera Level.",
        "The screen displayed Your task is to save the child.",
        "The screen showed a note reading Turn the Key.",
        "She watches him click the icon to help Mara and her two brothers turn the key.",
        "She watches him click the icon to help Mara and her younger brothers keep the camera level.",
        "She sees him press the control knob with the inscription Turn the Key.",
    ],
)
def test_a_caption_or_a_condition_is_not_a_new_scene(prompt):
    assert not quick_validate_story(prompt, language="en").passed, prompt


@pytest.mark.parametrize(
    "subject",
    [
        "Mara and John", "Lily and King", "the guard and his brother", "she and her mother",
        "the guards and the sailors", "her friends and the two older boys",
        "she and the other volunteers", "Dr. Chen and Mara", "you and I", "Mara, John and Lily",
    ],
)
def test_the_whole_subject_list_belongs_to_a_reported_condition(subject):
    for start in ("The prompt said Wait Until", "The screen instructed her to wait until", "The display said Wait While"):
        for action in ("Can Keep the Camera Level", "could turn the key", "can save the child"):
            story = f"{start} {subject} {action}."
            assert len(QuickValidator()._check_forbidden_words(story, "en")) == 1, story


@pytest.mark.parametrize(
    "modifier",
    ["gently", "twice", "again", "once more", "twice gently", "very carefully", "three times", "slowly", "once,"],
)
def test_action_modifiers_preserve_caption_and_instrument_distinctions(modifier):
    for part in ("control panel", "control knob", "button"):
        lead = f"She watched him touch the {part} {modifier} with "
        for label in ("the label Start the Cooling System", "the text Keep the Camera Level", "the words Turn the Key"):
            text = lead + label + "."
            assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text
        for tool in ("a cloth", "two fingers", "his hand"):
            story = lead + tool + " and turn the key."
            assert quick_validate_story(story, language="en").passed, story


@pytest.mark.parametrize(
    "item",
    ["a note", "a book", "a label", "a sign", "an old message", "a handwritten note", "a notice", "a letter"],
)
def test_displaying_an_object_is_distinct_from_reporting_its_words(item):
    for position in ("lying beside", "on the desk beside", "pinned above", "next to", "under"):
        story = f"The screen showed {item} {position} the old record player."
        assert quick_validate_story(story, language="en").passed, story
    for label in ("reading Turn the Key", "that said Keep the Camera Level", 'marked "Start the Cooling System"'):
        text = f"The screen showed {item} {label}."
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "action",
    [
        "rushes over", "runs back", "hurries forward", "rushes straight over", "runs off",
        "goes downstairs", "runs across the street", "hurries out of the room", "runs quickly",
        "runs as fast as possible", "runs down the stairs", "walks very quietly", "rushes up",
        "comes closer", "steps forward", "runs ahead", "reaches down", "heads outside",
    ],
)
def test_direction_or_manner_follows_a_new_finite_predicate(action):
    for act in ("save the child", "turn the key", "lift the heavy load"):
        story = f"She watches him click the icon to help Mara and John {action} to {act}."
        assert quick_validate_story(story, language="en").passed, story
        assert len(QuickValidator()._check_forbidden_words("Click " + story, "en")) == 1


@pytest.mark.parametrize(
    "scene",
    [
        "The screen showed a note that lay beside the old record player.",
        "The screen showed a message that was lying beside a record player.",
        "The screen showed a book that was open beside the old record player.",
        "The screen showed a label attached to the old record player.",
        "The screen said Wait until dawn, but Mara ran to save the child.",
        "The prompt said Wait until dawn, and then Mara ran to save the child.",
        "The prompt said Wait until dawn, then she ran to save the child.",
        "The prompt said Wait until dawn, and Mara ran to save the child.",
    ],
)
def test_a_location_or_new_sentence_does_not_report_text(scene):
    assert quick_validate_story(scene, language="en").passed, scene
    assert len(QuickValidator()._check_forbidden_words(scene + " Click Save.", "en")) == 1


@pytest.mark.parametrize(
    "prompt",
    [
        "The screen showed the words Please Keep The Camera Level.",
        "The screen displayed a reminder not to turn the key.",
        "The screen displayed a reminder for Mara to turn the key.",
        "The screen showed a warning against moving the heavy load.",
        "The screen showed an instruction for him to turn on the pump.",
        "The screen showed a tip on how to keep the camera level.",
        "She watches him click the icon to ask Mara and her two brothers to turn the key.",
        "She saw him touch the control panel gently with a printed label Keep the Camera Level.",
        "The prompt said Wait Until Lily, Mara, and John Can Keep the Camera Level.",
        "The prompt said Wait While Mara and John work to turn the key.",
        "The screen showed a note which read Turn the Key.",
    ],
)
def test_a_modified_label_or_a_subject_list_still_belongs_to_the_instruction(prompt):
    assert len(QuickValidator()._check_forbidden_words(prompt, "en")) == 1, prompt


@pytest.mark.parametrize(
    "content",
    [
        "the words Please Wait and You Must Keep the Camera Level",
        "the instruction Please Wait Until Dawn, and Then You Must Keep the Camera Level",
        'the message "Wait, and then you must turn the key"',
        "a reminder to wait and you should restart the engine",
        "the text Wait until noon, then you must save the child",
        "the words Stop While Mara and John Lift the Heavy Load",
        "a request that she wait and he should check the cooling system",
    ],
)
def test_explicit_displayed_instruction_owns_its_coordinated_actions(content):
    for verb in ("showed", "displayed"):
        text = f"The screen {verb} {content}."
        assert not quick_validate_story(text, language="en").passed, text
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1
    scene = 'The screen showed the words "Please Wait" and she ran to save the child.'
    assert quick_validate_story(scene, language="en").passed


@pytest.mark.parametrize("owner", ["the guards", "the two sailors", "James", "Chris", "Thomas", "the players", "Jess"])
@pytest.mark.parametrize("apostrophe", ["'", "’"])
def test_an_s_ending_possessive_marks_a_turn_not_a_light_switch(owner, apostrophe):
    for preposition in ("During", "On", "After", "At the end of"):
        for modifier in ("", " previous", " unusually long"):
            for target in ("the lights on the board flashed", "the radio on the screen flashed"):
                text = f"{preposition} {owner}{apostrophe}{modifier} turn {target}."
                issues = QuickValidator()._check_forbidden_words(text, "en")
                assert any("'turn'" in issue.lower() for issue in issues), text
    for noun in ("guards", "friends", "brothers"):
        story = f"She watched the {noun} turn the lights on."
        assert quick_validate_story(story, language="en").passed


@pytest.mark.parametrize(
    "description",
    [
        "that she had left", "that she wrote", "that he found", "that he had placed",
        "that they had dropped", "that she pinned up", "which he set down", "that Mara left",
        "that she would leave", "that the guard had left", "that he unfolded",
    ],
)
def test_a_relative_clause_describing_a_note_is_not_its_contents(description):
    for item in ("note", "book", "sign", "letter"):
        scene = f"The screen showed a {item} {description} beside the old record player."
        assert quick_validate_story(scene, language="en").passed, scene
        assert len(QuickValidator()._check_forbidden_words(scene + " Click Save.", "en")) == 1


@pytest.mark.parametrize(
    "accompanying",
    [
        "without dropping the heavy load", "despite carrying the heavy load",
        "without ever dropping the heavy load", "in spite of carrying the heavy load",
        "without tilting the spirit level", "without disturbing the record player",
        "despite having to keep the camera level", "without losing sight of the football player",
        "without taking his eyes off the water level", "despite playing a game of chess",
    ],
)
def test_a_concession_or_accompanying_action_is_not_the_label_of_a_control(accompanying):
    scene = f"She watched him click the icon {accompanying}."
    assert quick_validate_story(scene, language="en").passed, scene
    for prefix in ("Click the icon", "She saw him tap the button labeled Wait", "The screen instructed him to wait"):
        text = f"{prefix} {accompanying}."
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "speaker",
    [
        "The man holding the sign", "The man behind the screen", "The woman carrying a sign",
        "The guard standing behind the screen", "The woman in front of the display",
        "The man standing next to the screen", "Mara with the message", "The boy reading the sign",
        "The man holding the old sign", "The woman beneath the screen", "The woman who held the sign",
        "The man looking at the screen", "The guard near the sign", "The woman holding up the sign",
        "The man behind the display", "The man beside the sign", "The man by the screen",
    ],
)
def test_a_person_described_by_an_interface_object_can_report_speech(speaker):
    for action in ("touch the old record player", "play a game of chess", "keep the camera level", "turn the key"):
        text = f"{speaker} said she would {action}."
        assert quick_validate_story(text, language="en").passed, text
        for source in ("The sign", "The prompt on the screen", "The message on the sign"):
            message = f"{source} said she would {action}."
            assert len(QuickValidator()._check_forbidden_words(message, "en")) == 1, message


@pytest.mark.parametrize(
    "line",
    [
        "The screen showed a note that she must turn the key.",
        "The prompt said Wait and You Must Keep the Camera Level.",
        "The prompt said Wait Until Dawn, and Then You Must Turn the Key.",
        'The prompt said "Wait and You Must Keep the Camera Level".',
        "The screen instructed her to wait and she must keep the camera level.",
        "The prompt on the screen behind him said she would play a game of chess.",
        "The message displayed on the screen said she would play a game of chess.",
        "The message behind the screen said she would play a game of chess.",
        "The sign next to the screen said she would play a game of chess.",
        "The prompt at the top of the screen said she would turn the key.",
    ],
)
def test_an_explicit_request_or_interface_subject_cannot_be_lost_in_another_clause(line):
    assert len(QuickValidator()._check_forbidden_words(line, "en")) == 1, line


@pytest.mark.parametrize(
    "scene",
    [
        "The custodian of the display said she would turn the key.",
        "The man underneath the sign said she would touch the old record player.",
        "The man holding James' sign said she would touch the old record player.",
        "The woman who read the sign said she would play a game of chess.",
        "The screen showed a note that said nothing about the old record player.",
        "The man who was carrying the sign said she would play a game of chess.",
        "The girl with a handwritten sign said she would touch the old record player.",
    ],
)
def test_a_physical_sign_or_its_description_is_not_the_source_of_a_command(scene):
    assert quick_validate_story(scene, language="en").passed, scene


@pytest.mark.parametrize(
    "lead",
    [
        "Every single", "Each successive", "With each successive", "Every other",
        "With every single", "Every second", "Each new", "Each additional", "Every alternate",
        "Every newly granted", "Every consecutive", "With each passing", "Every subsequent",
        "Each and every", "With each additional", "Every third consecutive", "Per additional",
    ],
)
def test_frequency_is_a_complete_turn_reference_even_without_an_introductory_preposition(lead):
    for description in ("the lights on the board flash", "the radio on the screen flashes", "the fan on the desk stops"):
        text = f"{lead} turn {description}."
        assert not quick_validate_story(text, language="en").passed, text
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "scene",
    [
        "Every single evening they turn the lights on.", "Every night the guards turn the lights on.",
        "Each day they turn off the radio.", "With each passing day they turn the radio down.",
        "Every other morning we turn on the pump.", "The two guards each turn the lamps off.",
        "Every day the two guards turn on the pump.", "With a sharp click the lights turn on.",
    ],
)
def test_a_frequency_adverb_can_precede_the_actual_operator(scene):
    assert quick_validate_story(scene, language="en").passed, scene


@pytest.mark.parametrize(
    "content",
    [
        "Mara explaining why she must repair the old record player",
        "a musician who has to repair the old record player",
        "a boy who must lift a heavy load", "a mechanic who needs to restart the engine",
        "Mara explaining why she should keep the camera level",
        "a nurse describing why they have to save the child",
        "a child who must play a game of chess", "a guard explaining why he must turn the key",
        "two men who have to turn the radio off", "a woman who has to check the cooling system",
    ],
)
def test_the_person_in_the_picture_can_have_an_obligation(content):
    for verb in ("showed", "displayed"):
        scene = f"The screen {verb} {content}."
        assert quick_validate_story(scene, language="en").passed, scene
        assert len(QuickValidator()._check_forbidden_words(scene + " Click Save.", "en")) == 1


@pytest.mark.parametrize(
    "command",
    [
        "and Then Have Mara", "and Let Mara", "and Have John", "and Then Get John to",
        "and Ask Mara to", "and Help Mara", "and Then Tell Mara to", "and Remind Mara to",
        "and Make the Guard", "and Let the Other Guard", "and Then Instruct Mara to",
        "and Then Have Dr. Chen", "and Let Her", "and Make Him", "and Then Let Them",
    ],
)
def test_a_causative_imperative_inside_an_instruction_is_not_an_independent_subject(command):
    for action in ("Keep the Camera Level", "Turn the Key", "Lift the Heavy Load"):
        text = f"The prompt said Wait {command} {action}."
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "companion",
    [
        "carrying the heavy load", "still carrying the heavy load", "holding the camera level",
        "carefully lifting the heavy load", "keeping the camera level", "watching the water level",
        "moving the old record player", "balancing a heavy load", "playing a game of chess",
    ],
)
def test_a_comma_can_introduce_a_narrated_accompanying_action(companion):
    scene = f"She watched him click the icon, {companion}."
    assert quick_validate_story(scene, language="en").passed, scene
    for prefix in ("Click the icon", "The prompt said Wait", "He saw her tap the icon labeled Start"):
        command = f"{prefix}, {companion}."
        assert len(QuickValidator()._check_forbidden_words(command, "en")) == 1, command


@pytest.mark.parametrize(
    "separate_event",
    [
        "after she won the match", "after she rolled the dice", "before she rolled a die",
        "when she won the match", "while he rolled the dice", "once they won the match",
        "as soon as they won the match", "before he lost the match",
    ],
)
def test_a_separate_event_can_locate_a_physical_switching_action_in_time(separate_event):
    for switch in ("turn off the lamp", "turn off the radio", "turn the lights on", "turn the music down"):
        for story in (
            f"She could {switch} {separate_event}.",
            f"{separate_event.capitalize()}, she would {switch}.",
            f"She began to {switch} {separate_event}.",
        ):
            assert quick_validate_story(story, language="en").passed, story
            assert len(QuickValidator()._check_forbidden_words(story + " End your turn.", "en")) == 1


@pytest.mark.parametrize(
    "location",
    [
        "on the wall", "above the door", "in the corner", "beside the stairs", "by the doorway",
        "in front of them", "on the far wall", "next to the door", "in the old house",
        "on the wall behind him", "under the clock", "near the window", "at the top of the stairs",
    ],
)
def test_a_position_after_a_screen_does_not_remove_its_instruction(location):
    for action in (
        "instructed her to keep the camera level", "said Keep the Camera Level",
        "showed the words Keep the Camera Level", "said Start the Cooling System",
    ):
        text = f"The screen {location} {action}."
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text
        person = f"The woman standing {location} asked her to keep the camera level."
        assert quick_validate_story(person, language="en").passed, person


@pytest.mark.parametrize("device", ["lights", "lamps", "radios", "motors", "engines", "pumps", "fans", "heaters"])
def test_devices_can_also_switch_on_by_themselves(device):
    for state in ("on", "off"):
        text = f"The {device} turn {state} at dusk."
        assert quick_validate_story(text, language="en").passed, text
        assert len(QuickValidator()._check_forbidden_words("Click " + text, "en")) == 1
        assert len(QuickValidator()._check_forbidden_words(text + " End your turn.", "en")) == 1


@pytest.mark.parametrize(
    "scene",
    [
        "She would turn off the lamp because she won the match.",
        "She could turn off the lamp although she lost the match.",
        "She would turn the radio on once the boys had rolled the dice.",
        "She could turn on the radio long after they had won the match.",
        "Every day workers turn on the pump.", "Every morning guards turn the lights off.",
        "Each night volunteers turn on the lamps.", "Every morning people turn the radio on.",
        "Every night children turn off the lights.", "Every night both guards turn the lights off.",
        "With every passing day more people turn on the radio.",
        "The screen showed a guard explaining that he must turn the key.",
        "The screen showed a woman describing why she has to keep the camera level.",
        "The man holding the sign near the wall said he should turn the key.",
    ],
)
def test_a_separate_event_or_frequency_does_not_remove_an_actual_operator(scene):
    assert quick_validate_story(scene, language="en").passed, scene


@pytest.mark.parametrize(
    "prompt",
    [
        "The screen displayed Mara Must Keep The Camera Level.",
        "The screen displayed She Must Keep the Camera Level.",
        "The screen showed a note that she has to turn the key.",
        "The screen showed the words She Must Keep The Camera Level.",
        "The screen mounted on the wall said Keep the Camera Level.",
        "The screen hanging above the door instructed her to turn the key.",
        "The sign attached to the wall said Turn the Key.",
        "The screen at the far end of the room said Keep the Camera Level.",
        "The screen in the middle of the room said Start the Cooling System.",
    ],
)
def test_a_direct_request_is_not_a_pictured_operator(prompt):
    assert len(QuickValidator()._check_forbidden_words(prompt, "en")) == 1, prompt


@pytest.mark.parametrize(
    "scene",
    [
        'The screen showed a woman saying "I will repair the old record player."',
        "The screen showed Mara in distress because she must repair the old record player.",
        'The screen showed a girl whispering "I must keep the camera level."',
        "The screen showed a musician saying “I can repair the record player.”",
        "The screen showed a man crying because he must turn the key.",
        "The screen showed two people arguing over whether they should restart the engine.",
        "The screen showed a child upset that she has to turn off the lamp.",
        "The screen showed Mara in tears since she had to save the child.",
        "The screen showed the keeper complaining that he must lift the heavy load.",
    ],
)
def test_dialogue_and_obligations_of_people_in_the_picture_belong_to_them(scene):
    assert quick_validate_story(scene, language="en").passed, scene
    assert len(QuickValidator()._check_forbidden_words(scene + " Click Save.", "en")) == 1


@pytest.mark.parametrize(
    "location",
    [
        "John's board", "nearby towers", "the board", "their boards", "her desk", "screen",
        "nearby ships", "James’ console", "the desk by the window", "Mara’s screen", "towers nearby",
    ],
)
def test_a_turn_frequency_does_not_depend_on_the_location_of_the_lights(location):
    for lead in ("Every single", "Each successive", "With each new", "Per additional", "Every newly granted"):
        text = f"{lead} turn the lights on {location} flash."
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "directive",
    [
        "Be Sure to Keep the Camera Level", "Ensure Mara Keeps the Camera Level",
        "Be Certain to Turn the Key", "Remember to Turn the Key", "Be Ready to Restart the Engine",
        "Prepare to Save the Child", "Check That Mara Keeps the Camera Level",
        "Get Ready to Lift the Heavy Load", "Be Careful to Turn the Key", "Proceed to Save the Child",
        "Arrange for Mara to Turn the Key", "Have Mara Turn the Key", "Let the Guard Turn the Key",
    ],
)
def test_sequential_requests_inside_a_report_need_a_real_boundary_to_end_the_instruction(directive):
    for connector in ("and", "and Then", ", then", ", and then"):
        text = f"The prompt said Wait {connector} {directive}."
        assert not quick_validate_story(text, language="en").passed, text
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "position",
    [
        "mounted high on the wall", "that hung on the wall", "which hung over the door",
        "that was mounted on the wall", "which was hanging above the door", "mounted directly above the door",
        "hanging just above the door", "that was attached to the wall", "that stood in the corner",
        "mounted low by the door", "fixed firmly to the wall", "placed high on the shelf",
        "hanging from the ceiling", "hanging directly over the counter", "standing alone in the corner",
    ],
)
def test_a_modifier_of_the_installation_does_not_change_the_subject(position):
    for tail in ("said Keep the Camera Level", "instructed her to turn the key", "showed the words Save the Child"):
        instruction = f"The screen {position} {tail}."
        assert len(QuickValidator()._check_forbidden_words(instruction, "en")) == 1, instruction
    story = f"The man behind the screen {position} said she would turn the key."
    assert quick_validate_story(story, language="en").passed, story


@pytest.mark.parametrize(
    "state",
    [
        "the heavy load balanced on his shoulders", "his heavy load balanced on his shoulders",
        "a heavy load hanging from his back", "the heavy load still on his shoulders",
        "the old record player still humming", "the spirit level tucked under his arm",
        "the water level rising fast", "the cooling system running at full power",
    ],
)
@pytest.mark.parametrize("intro", ["", "with "])
def test_a_narrated_gesture_can_have_an_absolute_phrase(intro, state):
    action = f"click the icon, {intro}{state}."
    assert quick_validate_story("She watched him " + action, language="en").passed, action
    for command in ("Please ", "The prompt said ", "Tap the button marked "):
        assert len(QuickValidator()._check_forbidden_words(command + action, "en")) == 1


@pytest.mark.parametrize(
    "event",
    ["Having won the match", "Having rolled the dice", "Having lost the match", "Having already won the match"],
)
def test_a_completed_background_event_can_precede_or_follow_switching(event):
    for device in ("turn off the lamp", "turn on the radio", "turn the lights off"):
        for scene in (f"{event}, she could {device}.", f"She could {device}, {event.lower()}."):
            assert quick_validate_story(scene, language="en").passed, scene
            assert len(QuickValidator()._check_forbidden_words(scene + " End your turn.", "en")) == 1


@pytest.mark.parametrize(
    "game",
    [
        "The bubble in the level must be popped to earn an extra move.",
        "Pop the bubble in the level to earn an extra move.",
        "The bubble inside the level grants an extra move when popped.",
        "Pop the bubble in the level to earn two extra moves.",
        "The bubble inside the level grants three bonus moves.",
        "Pop the bubble in the level to earn ten points.",
        "To earn an extra move, pop the bubble inside the level.",
        "The bubble in the level must be popped to win the match.",
        "The bubble in the level is worth ten points.",
    ],
)
def test_a_move_or_reward_is_not_a_spirit_level_reading(game):
    assert not quick_validate_story(game, language="en").passed, game
    assert len(QuickValidator()._check_forbidden_words(game, "en")) == 1
    reading = "The bubble in the level stayed in the center."
    assert quick_validate_story(reading, language="en").passed
    assert len(QuickValidator()._check_forbidden_words(reading + " " + game, "en")) == 1


@pytest.mark.parametrize(
    "command",
    [
        "Get Started by Keeping the Camera Level", "Get Prepared to Turn the Key",
        "Get Used to Carrying the Heavy Load", "Be Prepared to Turn the Key",
        "Stay Focused on the Water Level", "Remain Seated and Keep the Camera Level",
        "Keep Focused on the Cooling System", "Stay Balanced and Keep the Camera Level",
        "Be Advised to Check the Cooling System", "Get Ready to Keep the Camera Level",
    ],
)
def test_a_participle_after_an_imperative_is_not_a_new_person_and_predicate(command):
    for connector in ("and", "and Then", ", then", ", and then"):
        text = f"The prompt said Wait{connector if connector.startswith(',') else ' ' + connector} {command}."
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "caption",
    [
        'in bold "Keep the Camera Level."', 'a large "Keep the Camera Level" warning',
        'in bold red letters "Turn the Key."', 'a flashing "Start the Cooling System" message',
        "a huge ‘Keep the Camera Level’ notice", "in small print “Lift the Heavy Load”",
        "in bright letters ‘Turn the Key’", "a bright red 'Save the Child' button",
        'in the corner "Get Started by Keeping the Camera Level."',
    ],
)
def test_a_style_or_a_position_before_displayed_text_is_not_a_speaker(caption):
    for verb in ("showed", "displayed"):
        text = f"The screen {verb} {caption}"
        if not text.endswith('."'):
            text += "."
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "operator",
    [
        "police", "personnel", "staff", "crew", "security personnel", "local police",
        "maintenance staff", "technical staff", "people", "schoolchildren", "workers", "two men",
    ],
)
def test_the_end_of_a_time_phrase_can_precede_an_operator_with_any_plural_form(operator):
    for time in ("Every morning", "Every evening", "Each night", "Every single day", "Every other Saturday"):
        for action in ("turn off the lamp", "turn off the radio", "turn the lights on"):
            text = f"{time} {operator} {action}."
            assert quick_validate_story(text, language="en").passed, text
            assert len(QuickValidator()._check_forbidden_words("Click " + text, "en")) == 1


@pytest.mark.parametrize(
    "relation",
    [
        "built", "repaired", "designed", "had built", "had repaired", "was fixing",
        "fixed", "had installed", "had put up", "cleaned", "was cleaning", "maintains",
        "painted", "had just mounted", "designed and built", "had designed and installed",
    ],
)
def test_a_screen_in_a_relative_clause_describes_the_speaker(relation):
    for device in ("screen that hung on the wall", "screen mounted high on the wall", "sign above the door"):
        source = f"The man who {relation} the {device}"
        for action in ("repair the old record player", "touch the old record player", "turn the key"):
            story = f"{source} said she would {action}."
            assert quick_validate_story(story, language="en").passed, story
            command = f"The {device} said she would {action}."
            assert len(QuickValidator()._check_forbidden_words(command, "en")) == 1, command


@pytest.mark.parametrize(
    "action",
    [
        "touch the old record player", "touch the spirit level", "push the heavy load",
        "touch the old heating system", "turn the key", "press the button to turn the lights off",
        "touch the old brass spirit level", "repair the old record player", "play a game of chess",
    ],
)
def test_local_noun_checks_do_not_drop_the_speaker_at_the_short_window_boundary(action):
    device = "the screen that was mounted high on the wall"
    story = f"The man who had designed and installed {device} said she would {action}."
    assert len(story) > 96
    assert quick_validate_story(story, language="en").passed, story
    for command in ("Click " + story, f"{device} said she would {action}."):
        assert len(QuickValidator()._check_forbidden_words(command, "en")) == 1, command


@pytest.mark.parametrize(
    "speech",
    [
        "saying to Mara", "saying to her daughter", "whispering to the guard",
        "saying softly to Mara", "saying to her daughter softly", "whispering to Dr. Chen",
        "saying to the old woman", "saying to Mara and John", "telling her daughter",
        "asking the young guard", "saying to her", "saying to the two children",
        "saying to her youngest child", "calling out to John", "telling Mara",
    ],
)
def test_named_listeners_do_not_turn_a_pictured_conversation_into_a_prompt(speech):
    for quote in ('"I will repair the old record player."', '“I must turn the key.”'):
        story = f"The screen showed a woman {speech} {quote}"
        assert quick_validate_story(story, language="en").passed, story
        assert len(QuickValidator()._check_forbidden_words(story + " Click Save.", "en")) == 1
    for label in ("in bold", "in the corner", "in large letters", "in bright yellow"):
        text = f'The screen displayed {label} "Turn the Key."'
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "interval",
    [
        "Every two hours", "Every few minutes", "Every five seconds", "Every six months",
        "Every three days", "Every two weeks", "Every few nights", "Every two years",
        "Every two shifts", "Every ten minutes", "Every two Saturdays", "Every other hour",
        "Every two or three hours", "Every 24 hours", "Every few weekends",
    ],
)
def test_a_multi_unit_time_phrase_can_precede_a_device_operator(interval):
    for actor in ("workers", "staff", "personnel", "guards"):
        for action in ("turn off the lamp", "turn the radio down", "turn the lights on"):
            story = f"{interval} {actor} {action}."
            assert quick_validate_story(story, language="en").passed, story
            assert len(QuickValidator()._check_forbidden_words("Click " + story, "en")) == 1
    assert len(QuickValidator()._check_forbidden_words(
        "Every single turn the lights on John's board flash.", "en"
    )) == 1


@pytest.mark.parametrize(
    "place",
    ["stairs", "stairway", "stairwell", "road", "path", "trail", "steps", "staircase"],
)
def test_the_long_speaker_window_cannot_supply_route_evidence(place):
    lead = (
        f"She left the {place} behind. They settled at a table beside the fireplace, "
        "shuffled the deck, and agreed that everyone would draw twice. On the first "
    )
    assert place in lead[-256:] and place not in lead[-96:]
    for action in ("she drew two cards", "she drew a card", "she moved her pawn", "he played a card"):
        game = f"{lead}turn {action}."
        assert not quick_validate_story(game, language="en").passed, game
        assert len(QuickValidator()._check_forbidden_words(game, "en")) == 1
    # Keep a genuine mention in the local story.
    scene = f"She climbed the {place}. Halfway up the first turn she found a tread."
    assert quick_validate_story(scene, language="en").passed, scene


@pytest.mark.parametrize(
    "draw",
    ["she drew two cards", "he draws a card", "the boy drew three cards", "she drew another card", "they drew 2 cards"],
)
def test_drawing_cards_on_a_turn_is_a_move_even_with_nearby_stairs(draw):
    game = f"She sat by the stairs. On the first turn {draw}."
    assert len(QuickValidator()._check_forbidden_words(game, "en")) == 1, game
    scene = f"At the first turn of the stairs {draw} from an old envelope."
    assert quick_validate_story(scene, language="en").passed, scene

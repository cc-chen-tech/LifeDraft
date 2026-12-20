"""Instrument and movement references from the drafts, plus counterexamples."""

import pytest

from src.ai.quick_validator import quick_validate_story

from tests.compare_story_signals import advisory_words, assert_disposition, check_prior_count, control_words, signal_words

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "text",
    [
        "She slid the level into the gap and watched the bubble tremble.",
        "The brass level lay between them on the workbench, its bubble still floating.",
        "The brass level lay on the workbench, its bubble floating. Mara took the level gently.",
        "She took out the brass level and laid it across the plate's worn edge.",
        "She held a spirit level. He looked at the level on the plate, then at her.",
        '"I can re-level the plate and re-observe a few reference stars."',
        "She set the level on its tripod. Mara moved the level a quarter turn.",
        "Mara glanced at the level, still resting on the plate, its bubble a hair off.",
        "Your mother left the level on the desk for a reason.",
        "She took the level in her hand.",
        'They were playing chess. "After we finish our game."',
        "They were playing chess. They finished their game.",
        "She stood alone in the room with the level in her hand.",
        "She held a spirit level. Mara wrote the reading down and moved the level a quarter turn.",
        "She set the level again and sighted along the track, the brass bubble trembling.",
        "The mill wheel caught the current and began, at last, to turn.",
        "He is the only one left who knows how to turn it without breaking it.",
        '"Turn what?" a voice said from the doorway.\n\n"The wheel."',
        "He worked the gear loose. But if you want it to turn, we must fix it.",
        "She touched the wheel. A weekend to make it turn. A season to make it honest.",
        "“They'll want to turn this into a café, I expect.”",
        "“Then you've got until Thursday to turn one into the other.”",
        "You'll want to turn it back by hand, not let it slam.",
        "The stairway spiraled upward. Mara counted each turn as she climbed.",
        'The stairwell waited above her. "One more turn," she said. '
        + "She had no lamp with her, only her bag of tools. " * 5
        + "She could take the first turn in the dark.",
        'Two men were playing chess. "Come back when we’ve finished our game," one said.',
    ],
)
def test_specific_physical_reading_preserves_every_independent_control(text):
    assert control_words(text) == []
    assert quick_validate_story(text, language="en").passed
    for commands in ("Select Level. End your turn.", "Click New Game. Press Save."):
        assert len(control_words(text + " " + commands)) == 2
        assert len(control_words(commands + " " + text)) == 2


@pytest.mark.parametrize(
    "text",
    [
        "She completed the brass level.",
        "He played the level in her hand.",
        "She finished the brass level, its bubble still floating.",
        "They were playing chess. Finish our game.",
        "They were playing chess. On the screen they finished our game.",
        "They were playing chess. In the app we finished our game.",
        "She lifted the spirit level. They unlocked the level on the screen.",
        "He left the level on the desktop computer.",
        "He left the level on the desk in the menu.",
        "She picked up the spirit level. She took the level up to ten.",
        "Press Re-Level the Plate.",
        "Click Turn it back by hand.",
        "Mara had a wheel. He gave her one extra turn.",
        "The wheel caught the current and began to turn to earn five points.",
        "Roll the dice to make it turn.",
        "Click Turn One Into The Other.",
        "Wait for your turn one step from the goal.",
        "The stairwell was there. He rolled the dice. He took the first turn in the dark.",
        "She set the level on the bench. In the settings, she moved the level a quarter turn.",
        "She signed in to turn the bonus into a reward.",
        '"Turn what?" a voice said from the doorway. "The wheel on the screen."',
        "She climbed the stairs. Mara counted each turn as she rolled the dice.",
        "The stairwell waited above her. She could take the first turn in the match.",
        "They played chess. After the roll, he could take the first turn in the dark.",
        "They played chess. Click Finish Our Game.",
        "They played chess. They finished our game on the display.",
        "They played chess. Start a new game.",
        "They finished our game.",
    ],
)
def test_evidence_for_a_control_or_game_move_still_wins(text):
    assert signal_words(text)
    assert_disposition(text, edit=text.startswith("Click ") or " Click " in text or " Start a new game." in text)


@pytest.mark.parametrize(
    "text",
    [
        "She made a sharp turn in the round tower.",
        "She watched the wheel turn in the round chamber.",
        "She took the first turn in the round stairway.",
        "They sat at the chessboard. They finished their game.",
        "They left the app. Outside, two men were playing chess. They finished their game.",
        "She counted each turn as she climbed the stairs.",
        "She counted every turn as she ascended the spiral staircase.",
        "The stairway had rusted into a spiral. She counted each turn as she climbed, careful of the gaps.",
    ],
)
def test_locations_and_physical_antecedents(text):
    assert not control_words(text)
    assert len(control_words(text + " Click End Turn.")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "She watched the wheel turn in the round.",
        "The stairs were steep. She took the first turn of the match.",
        "They were playing chess in the app. They finished their game.",
        "The chessboard glowed on the screen. They finished their game.",
        "On the screen the chessboard glowed. They finished their game.",
        "A virtual chessboard appeared. They finished their game.",
        "They were playing chess. They switched to the app. They finished their game.",
        "They were playing chess. They opened an online chessboard. They finished their game.",
        "In the online tournament, she counted each turn as she climbed the leaderboard.",
        "She counted each turn as she climbed the chess rankings.",
        "She counted each turn as she climbed.",
        "The stairs were steep. She counted each turn as she climbed the leaderboard.",
        "She saw the stairway. In the tournament she counted each turn as she climbed.",
        "A stairwell appeared on screen. She took the first turn in the dark.",
        "The stairs were dim. He earned a bonus. He took the first turn in the dark.",
    ],
)
def test_match_and_display_signals_leave_independent_commands_intact(text):
    assert advisory_words(text)
    assert_disposition(text, edit=False)


@pytest.mark.parametrize(
    "scene",
    [
        "She watched the wheel turn, its rim cracked at two points.",
        "She let it turn, checking the alignment at two points.",
        "She made the wheel turn, checking the rim at three points.",
        "She watched the wheel turn, tracing a line between two points.",
        "He watched the wheel turn, noting the two points where the rim bent.",
        "She watched the wheel turn, looking for two reference points.",
        "She watched the wheel turn, looking for the marked points.",
        "She watched the wheel turn, looking for its balance point.",
        "She took the first turn in the dark stairwell.",
        "He took the second turn in the fog along the mountain road.",
        "She took the first turn in the dark, then stepped onto the stairs.",
        "He took the third turn in the mist on the forest trail.",
    ],
)
def test_geometry_and_paths_with_a_location_after_the_action(scene):
    assert not control_words(scene)
    assert len(control_words(scene + " End your turn.")) == 1
    assert control_words("Click " + scene)


@pytest.mark.parametrize(
    "scene",
    [
        "She let it turn to earn two points.",
        "She let it turn, earning fifteen points.",
        "She watched the wheel turn and received 20 points.",
        "She let it turn, which gave her three points.",
        "She let it turn, scoring two points.",
        "She let it turn for two points.",
        "She let it turn for 20 extra points.",
        "She let it turn, earning 15 bonus points.",
        "She watched the wheel turn and collected thirty points.",
        "She let it turn and earned two extra moves.",
        "She took the first turn in the dark stairwell on the screen.",
        "He took the second turn in the fog along the mountain road and rolled the dice.",
        "He took the second turn in the fog along the mountain road to earn five points.",
        "She took the second turn in the mist. She saw the stairs.",
        "Click Take the First Turn in the Dark Stairwell.",
    ],
)
def test_scoring_and_control_signals_beat_locations(scene):
    assert signal_words(scene)


@pytest.mark.parametrize(
    "scene",
    [
        "A stairwell appeared on screen. She took the first turn in the dark stairwell.",
        "A mountain road appeared on screen. He took the second turn in the fog along the mountain road.",
        "A virtual road appeared. The driver took the first turn in the mist along the road.",
        "A staircase appeared in the app. She counted each turn as she climbed the stairs.",
        "The screen showed the stairwell. It was dark. She took the first turn in the dark stairwell.",
    ],
)
def test_repeating_an_onscreen_route_is_not_a_change_of_scene(scene):
    assert advisory_words(scene)


@pytest.mark.parametrize(
    "scene",
    [
        "She closed the app. Outside she climbed the stairs. She took the first turn in the dark stairwell.",
        "The screen showed a road. Outside she counted each turn as she climbed the stairs.",
        "The wheel began to turn. A ten-point score appeared on the screen.",
    ],
)
def test_an_independent_physical_location_does_not_inherit_the_display(scene):
    assert not control_words(scene)


@pytest.mark.parametrize(
    "scene",
    [
        "She let it turn and was rewarded with 20 points.",
        "She watched the wheel turn, adding 20 points to her score.",
        "She watched the wheel turn, and 30 points were awarded.",
        "Twenty points were awarded each time they turn.",
        "She watched the wheel turn, and was awarded a total of twenty points.",
        "Her score rose by five points as she watched the wheel turn.",
        "She let it turn and was credited with 300 points.",
        "She let it turn; the referee gave Mara an extra 5 points.",
        "She let it turn, which added ten bonus points to her total.",
        "She let it turn, losing 10 points from her score.",
        "The wheel gave a slow turn, earning the team ten points.",
    ],
)
def test_rewards_can_be_passive_or_adjust_an_existing_score(scene):
    assert advisory_words(scene)


@pytest.mark.parametrize(
    "scene",
    [
        "The screen showed a road. Outside, she took the first turn in the fog along a different mountain trail.",
        "She studied a trail on the display. Back outside, she took the second turn in the mist along another path.",
        "The screen showed a stairwell. In real life, she counted each turn as she climbed the stone staircase.",
        "The app showed the road. In the real world he took the first turn in the fog on the road.",
        "She watched the wheel turn, and the survey points were added to the map.",
        "She let it turn after the calibration points were added.",
        "She watched the wheel turn, and two points were added to the diagram.",
        "She watched the wheel turn, and three reference points were added to the survey.",
    ],
)
def test_an_explicit_physical_scene_and_map_points_are_ordinary(scene):
    assert not control_words(scene)
    assert len(control_words(scene + " Click End Turn.")) == 1


@pytest.mark.parametrize(
    "scene",
    [
        "The screen showed the road. He took the first turn in the fog on the road.",
        "The screen showed the road. Outside the village he took the first turn in the fog on the same road.",
        "The screen showed the road. Outside, he took the first turn in the fog on another path in the app.",
        "The screen showed a stairwell. In real life, she counted each turn as she climbed the leaderboard.",
        "The screen showed the road. Outside, he took the first turn in the fog on another trail and earned ten points.",
        "She watched the wheel turn, which won her twenty points.",
        "She let it turn, which cost her ten points.",
        "The wheel began to turn, winning them three points.",
        "She let it turn, which costs him two points.",
        "She watched the wheel turn, and points were added to her score.",
        "She watched the wheel turn, and 20 points were added to their total.",
        "She let it turn, and five points were deducted from her score.",
    ],
)
def test_new_locations_and_score_changes_keep_game_evidence(scene):
    assert advisory_words(scene)


@pytest.mark.parametrize(
    "scene",
    [
        "She carried her notebook and her tape and her level through the dim round room.",
        "He carried a ruler, a pencil and a level into the shed.",
        "She closed her notebook and tucked the level under her arm.",
        "He tucked his level under his arm.",
        "She set the level down and knelt to take her first reading.",
        "She put the level down and checked the bubble.",
        "She held up the level.",
        "He holds up his level.",
        "The bubble of the level trembled slightly.",
        "She looked at the keys, then at the level in her hands.",
        "He looked at the level in his hand.",
        "It changes the load on the ring.",
        "Opening the shutter changed the load on the frame.",
        "The bubble held. She slid the level sideways along the sill.",
        "He slides the level across the board.",
        "She climbed the spiral stairs slowly, one hand on the rail. "
        "The smell of dust grew stronger with each turn.",
        "He climbed the stairs. With every turn the light grew dimmer.",
        "She felt for the gears and found them stiff. It could be cleaned. It could be made to turn again.",
        "The old wheel can be made to turn again.",
    ],
)
def test_physical_measurement_and_travel_retain_their_meaning(scene):
    assert not control_words(scene)
    assert len(control_words(scene + ' Press Save. End your turn.')) == 2


@pytest.mark.parametrize(
    "text",
    [
        "He carried his bonus into the level.",
        "She completed the level in her hands.",
        "The level in her hand was playable.",
        "She set the level down to easy.",
        "She put the level down and pressed Start.",
        "She held up the level selector.",
        "She held up the level 3 badge.",
        "She held up the level and won ten points.",
        "She tucked the level under her arm on screen.",
        "The bubble of the level on the screen trembled.",
        "Choose Slide the level along the sill.",
        "He slid the level across the board for five points.",
        "She slid the level sideways along the menu.",
        "She climbed the stairs. She won a point with each turn.",
        "On screen she climbed the stairs. The lights dimmed with each turn.",
        "He took the stairs. With every turn a new reward appeared.",
        "With each turn she closed another door.",
        "The dice rolled. It could be made to turn again.",
        "The wheel can be made to turn again for five points.",
        "Press Load on the ring.",
        "She changed the load on the ring on the screen.",
        "Click the button labeled “It changes the load on the ring.”",
    ],
)
def test_scores_displays_and_bare_labels_still_require_a_rewrite(text):
    assert len(signal_words(text)) == 1


@pytest.mark.parametrize(
    "text,expected",
    [
        ("The device was stuck. It could be made to turn clockwise.", 0),
        ("She examined the device. It could be made to turn off the lights.", 0),
        ("The device can be made to turn the key.", 0),
        ("She tried the wheel. It could be made to turn again.", 0),
        ("The gears had seized. It could be cleaned. It could be made to turn again.", 0),
        ("The wheel appeared on the screen. It could be made to turn again.", 1),
        ("The wheel appeared on the screen. It was rusty. It could be made to turn again.", 1),
        ("He saw a virtual wheel. It could be made to turn again.", 1),
        ("The gears appeared on the leaderboard. They can be made to turn again.", 1),
        ("Press the button labeled “The wheel can be made to turn again.”", 1),
        ("The wheel could be made to turn again for ten points.", 1),
    ],
)
def test_restoring_motion_checks_the_source_and_keeps_explicit_objects(text, expected):
    check_prior_count(text, expected)


@pytest.mark.parametrize(
    "text",
    [
        "He rolled the dice. The wheel could be made to turn clockwise.",
        "He moved a pawn. The wheel could be made to turn the key.",
        "She rolled the dice. The wheel could be made to turn off the lights.",
        "With each turn of the tide, the boats rose.",
        "With each turn of events, she grew more nervous.",
        "With every turn of the tide, the harbor filled.",
        "He sat by the stairs. With every turn of events, she frowned.",
        "The trail narrowed with every turn of the path.",
    ],
)
def test_explicit_complements_take_precedence_over_inferred_motion(text):
    assert not control_words(text)
    assert len(control_words(text + " Press Save. End your turn.")) == 2


@pytest.mark.parametrize(
    "text",
    [
        "She pressed her palm to the lock and heard something turn inside, slow as a planet.",
        "He felt something turn inside the door.",
        "She felt the morning's small victory turn into something larger and less certain.",
        "He watched the child’s fear turn into something else.",
        "My name is Mara, and I intend to find out what it would take to turn the lamp back on.",
        "She asked him to turn the radio back off.",
        "“Turn the pump back on,” she whispered.",
        "The stairway had rusted into a slow, groaning spiral, and Mara counted each turn as she climbed. At the ninth turn, the railing gave way beneath her grip.",
        "She climbed the wooden stairs. The wind came through the worn boards under her bare feet. The house shook. At the second turn, the handrail broke.",
        "Someone had pried up a tread in this stairwell. She took the keys from her belt and held them up to the flashlight. \"One turn at a time,\" she said, and started up.",
        "She was in the stairwell. “One turn at a time,” he said, and started down.",
        "She held the spirit level up against the doorframe. The bubble drifted a hair to the left. \"But you're the first to bring a level.\"",
        "She looked at the track again, the level's bubble trembling at the edge of its ring.",
        "The level’s bubble trembled. She had a level she had to return by evening, and a notebook full of figures. She looked at the level, then at the door.",
        "She looked at the level one more time. The bubble held. She slid the level a hand’s width left. The bubble shivered, then climbed.",
        "She slid the level a hand's width right. The bubble shivered.",
        "She held a spirit level. " + "Rain rattled at the window. " * 48 + "He was the first to bring a level.",
    ],
)
def test_measurement_and_movement_survive_changes_of_subject(text):
    assert not control_words(text)
    assert len(control_words(text + " Press Save. End your turn.")) == 2


@pytest.mark.parametrize(
    "text",
    [
        "Click Turn the Lamp Back On.",
        "Press the button labeled “Turn the lamp back off.”",
        "On your turn the lights back on the board flash.",
        "Spend a turn to light the lamp.",
        "Turn the lamp back on to earn ten points.",
        "Click “She heard something turn inside.”",
        "She heard something turn inside for five points.",
        "On her turn inside the dungeon, she rolled the dice.",
        "He saw his bonus turn into something else.",
        "She felt the change turn into something worth ten points.",
        "Click “She felt her fear turn into something larger.”",
        "At the ninth turn, the railing gave way.",
        "She climbed the stairs on the screen. The wind blew along the wall. She waited for a long moment at the landing. At the ninth turn, the railing gave way.",
        "She climbed the staircase. Then he rolled the dice. She looked away for a long moment. The house creaked in the wind. At the ninth turn, the railing collapsed.",
        "She climbed the staircase. She stopped to rest for a moment, then waited a little longer. She closed her eyes and counted out loud. On the ninth turn, the railing gave way.",
        "\"One turn at a time,\" she said, and started up.",
        "She found the stairs. \"One turn at a time,\" she said.",
        "She saw the stairwell on screen. \"One turn at a time,\" she said, and started up.",
        "He rolled the dice on the stairs. \"One turn at a time,\" she said, and started up.",
        "She stood on the stairs. \"One turn at a time,\" she said, and started up for ten points.",
        "She climbed the stairs on screen. At the ninth turn, the railing gave way.",
        "She rolled the dice on the stairs. At the ninth turn, the railing gave way.",
        "The stairs were on a board. At the ninth turn, the railing gave way.",
        "At the ninth turn, the railing on the virtual stairs collapsed.",
        "She climbed the stairs. At the ninth turn, the railing gave her a bonus.",
        "She tapped to turn the lamp back on.",
        "She clicks to turn the lamp back on.",
        "The boards were on the stairs. At the second turn, the railing broke.",
        "She reached the stairs. The boards were marked with points. At the second turn, the railing broke.",
        "She saw a spirit level on screen. She had a level she had to return by evening.",
        "She held a spirit level. She received five points. She looked at the level.",
        "She slid the level a hand’s width left on screen.",
        "She felt something turn inside for five points.",
        "She saw her score turn into something larger.",
        "Click Bring a Level.",
        "She was the first to bring a level.",
        "She looked at the level, then at the door.",
        "She held a spirit level. She opened the menu. She was the first to bring a level.",
        "The spirit level appeared on screen. He was first to bring a level.",
        "She held the spirit level. She was the first to bring a level for five points.",
        "She held a spirit level. Click Bring a Level.",
        "She held a spirit level. She unlocked a level she had to return to.",
        "She saw the level's bubble trembling on the screen.",
        "She slid the level a hand's width left to score points.",
        "She held a spirit level. Then she reached the next level.",
        "She held a spirit level. She had a level she had to return to for another reward.",
        "She held a spirit level. The menu appeared. She looked at the level.",
        "She held a spirit level. Her score changed. She looked at the level, then at the door.",
        "She held a spirit level. " + "Rain rattled at the window. " * 65 + "He was the first to bring a level.",
    ],
)
def test_directives_and_rewards_cannot_borrow_a_physical_object(text):
    assert len(signal_words(text)) >= 1


@pytest.mark.parametrize(
    "expected,text",
    [
        (2, "On screen the level’s bubble trembled. She checked the level."),
        (2, "He unlocked the level’s bubble trembling at the edge. She checked the level."),
        (1, "She heard something turn inside a virtual box."),
        (1, "She saw her fear turn into something larger on a virtual board."),
        (1, "On a virtual panel she had to turn the lamp back on."),
        (1, "She watched the level's bubble trembling in a virtual vial."),
        (1, "She slid the level a hand’s width left on the virtual panel."),
        (1, "On screen the staircase was visible. At the ninth turn, the railing gave way."),
        (1, "He was trying to bring a level. She took the stairs. At the second turn, the handrail was cold."),
        (0, "She inspected a narrow staircase. At the second turn, the handrail was cold."),
        (1, "On screen she saw the staircase. " + "It was cold. " * 38 + '"One turn at a time," she said, and started up.'),
        (1, "On screen she held a spirit level. " + "It was cold. " * 117 + "She looked at the level."),
    ],
)
def test_inferred_references_keep_virtual_scenes_separate(expected, text):
    check_prior_count(text, expected)


@pytest.mark.parametrize(
    "expected,text",
    [
        (0, "At the second turn, the railing along the path broke beneath her hand."),
        (1, "Click At the next turn, the handrail along the path broke."),
        (1, "At the next turn, the railing along the virtual road broke."),
        (1, "She rolled the dice. At the next turn, the railing gave way."),
        (0, "At the next turn, the handrail along the road gave way."),
        (0, "At the third turn the banister along the trail shook."),
        (0, "The path climbed through the woods. At the third turn, the railing gave way."),
        (0, "The coastal road curved above the bay. At the ninth turn, the railing broke."),
        (0, "She followed the path. She tried to catch her breath, then she stopped to rest for a moment. At the third turn, the railing cracked."),
        (1, "At the second turn, the railing along the virtual path broke beneath her hand."),
        (1, "The road appeared on screen. At the second turn, the railing broke."),
        (1, "She rolled dice on the path. At the third turn, the railing broke."),
        (1, "At the third turn, the railing along the trail earned ten points."),
        (1, "Click “At the second turn, the railing along the path broke.”"),
        (0, "The level's bubble trembled as her phone rang."),
        (0, "She used her phone as a torch and watched the level's bubble drift slowly left."),
        (0, "The level’s bubble trembled beside a tablet."),
        (0, "She set the level a hand's width left of the frame and watched the bubble tremble."),
        (0, "She checked the level a hand's width left of the doorframe, its bubble trembling."),
        (0, "She set the level a hand’s width right of the frame and watched the bubble tremble."),
        (0, "He used his phone as a light and heard something turn inside."),
        (0, "She put down the phone to turn the lamp back on."),
        (0, "She held a spirit level. Her phone rang. She looked at the level."),
        (1, "She watched the level's bubble tremble on her phone."),
        (1, "Her tablet showed the level’s bubble trembling."),
        (1, "She watched the level's bubble tremble on the screen."),
        (1, "She checked the level a hand's width left on the screen, its bubble trembling."),
        (1, "He slid the level a hand’s width left on his tablet."),
        (1, "She checked the level a hand's width left of the console to earn ten points."),
        (1, "She heard something turn inside on her phone."),
        (1, "She tapped to turn the lamp back on."),
        (1, "He watched the level's bubble tremble in a virtual vial while his phone rang."),
        (1, "She held a spirit level on her tablet. She looked at the level."),
    ],
)
def test_route_and_tool_descriptions_keep_physical_evidence(expected, text):
    check_prior_count(text, expected)
    assert len(control_words(text + " Press Save. End your turn.")) == len(control_words(text)) + 2


@pytest.mark.parametrize(
    "expected,text",
    [
        (1, "Her tablet was displaying the level’s bubble trembling."),
        (1, "Her phone was showing the staircase. At the second turn, the railing broke."),
        (1, "Her computer is displaying the level's bubble trembling."),
        (1, "The tablet had been displaying the level’s bubble trembling."),
        (1, "The phone has shown the stairs. At the second turn, the railing broke."),
        (1, "The computer will be showing the staircase. At the second turn, the railing broke."),
        (1, "The phone could have been showing the stairs. At the second turn, the railing broke."),
        (1, "The phone is still showing the staircase. At the second turn, the handrail broke."),
        (1, "Her phone’s showing the staircase. At the second turn, the railing broke."),
        (1, "Her tablet had already been displaying the level's bubble trembling."),
        (1, "The phone now shows the stairwell. At the ninth turn the railing broke."),
        (1, "Her phone was showing the stairs. “One turn at a time,” he said, and started up."),
        (1, "He had to turn the lamp back on as the tablet was displaying the switch."),
        (0, "She used her phone as a torch and watched the level's bubble drift slowly left."),
        (0, "The phone was ringing as she climbed the staircase. At the second turn, the railing broke."),
        (0, "Her phone lit the stairway. At the second turn, the railing broke."),
        (0, "The level's bubble trembled as her phone was ringing."),
        (0, "She rolled up her sleeves on the stairs. At the second turn, the handrail broke."),
        (0, "She rolled her shoulders as she climbed the stairs. At the second turn, the handrail broke."),
        (0, "He rolled a barrel down the path. At the third turn, the railing broke."),
        (0, "Rolling fog hid the stairs. At the third turn, the handrail broke."),
        (0, "Thunder rolled over the road. At the third turn, the handrail broke."),
        (0, "He can roll up his sleeves on the stairs. At the second turn, the handrail broke."),
        (0, "A roll of rope lay on the staircase. At the second turn, the handrail broke."),
        (0, "The loose nut rolls along the stairs. At the second turn, the railing broke."),
        (0, "She laid a tool roll beside the path. At the second turn, the handrail broke."),
        (1, "Press Roll on the stairs. At the second turn, the handrail broke."),
        (1, "She clicked Roll on the stairs. At the second turn, the handrail broke."),
        (1, "She clicked the button labeled “Roll” on the stairs. At the second turn, the handrail broke."),
        (1, "She rolled a red die on the stairs. At the second turn, the handrail broke."),
        (1, "He rolled an eleven on the stairs. At the third turn, the handrail broke."),
        (1, "He rolled 2d6 on the stairs. At the third turn, the handrail broke."),
        (0, "She rolled two barrels on the stairs. At the second turn, the handrail broke."),
        (0, "She rolled a heavy barrel down the stairs. At the second turn, the handrail broke."),
        (0, "They rolled a cart down the path. At the next turn the railing collapsed."),
        (0, "She rolled up both sleeves on the staircase. At the next turn, the banister broke."),
        (1, "She rolled the die on the stairs. At the second turn, the handrail broke."),
        (1, "He rolled a six on the stairs. At the second turn, the handrail broke."),
        (1, "He rolled two sixes on the stairs. At the second turn, the handrail broke."),
        (1, "He rolled doubles on the stairs. At the second turn, the handrail broke."),
        (1, "She rolled her die on the stairs. At the second turn, the railing broke."),
        (1, "He rolled a d20 on the stairs. At the second turn, the railing broke."),
        (1, "She rolled her shoulders and rolled the dice on the stairs. At the second turn, the railing broke."),
        (1, "She rolled the dice on the stairs. At the second turn, the handrail gave way."),
        (1, "He rolled up his sleeves on screen and climbed the stairs. At the third turn, the handrail broke."),
        (1, "He rolled up his sleeves on the stairs. At the third turn, the handrail earned ten points."),
    ],
)
def test_display_verb_forms_and_the_object_of_a_roll(expected, text):
    check_prior_count(text, expected)
    assert len(control_words(text + " Press Save. End your turn.")) == len(control_words(text)) + 2


@pytest.mark.parametrize(
    "expected,text",
    [
        (0, "She still hadn't found the nerve to turn it in a lock."),
        (0, "Then a groan, a shriek of old metal, and the wheel gave—one full turn."),
        (0, "She set the level on the rail, crouched, and watched the bubble shiver. He looked at her level, then at her."),
        (0, "She looked at her notebook, at the shivering bubble of the level, at the green dome overhead."),
        (0, "\"Who left the level in the shed?\" \"The level was my father’s.\" She lifted the level, sighted along the worn frame, and laid it flat. A bubble drifted. She was carrying the level toward the workshop."),
        (0, "He decided to turn it in the lock."),
        (0, "She saw him turn it in the old lock."),
        (0, "He tried to turn it in a rusty lock."),
        (0, "She tried to turn it inside the lock."),
        (0, "Turn it in the lock."),
        (0, "At last the wheel gave — one full turn."),
        (0, "The crank gave – a complete turn."),
        (0, "The gear gave one full turn."),
        (0, "The handle gave, one full turn."),
        (0, "The wheel gave a slow turn."),
        (0, "The wheel gave—one grinding turn."),
        (0, "Mara placed the level on the windowsill. He looked at the level, then at her."),
        (0, "She left the level in the workshop. He lifted the level."),
        (0, "He left the level in the shed. She carried the level toward the workshop."),
        (0, "The carpenter set the level on the sill. She looked at the level. He lifted the level."),
        (0, "He set the level on the rail. He checked the level, then carried the level toward the workshop."),
        (0, "She held a spirit level. She was carrying the level toward the workshop."),
        (0, "She watched the trembling bubble of the level."),
        (0, "He examined the drifting bubble of his level in the fading light."),
        (0, "He looked at the still drifting bubble of the level."),
        (0, "She set the level on the tripod. She checked the level. Then she looked at the level."),
        (0, "Her phone rang. She set the level on a desk. She looked at the level."),
        (1, "Click Turn It In The Lock."),
        (1, "Click the button labeled “Turn it in the lock.”"),
        (1, "The screen asked her to turn it in a lock."),
        (1, "Spend a turn in the lock."),
        (1, "Use a turn to open the lock."),
        (1, "On your turn it in a lock will flash."),
        (1, "She had to turn it in a lock to earn five points."),
        (1, "Click to turn it in the lock."),
        (1, "She wanted to turn it in a lock on screen."),
        (1, "He paused for one full turn."),
        (1, "The wheel gave him one full turn."),
        (1, "The wheel gave—one free turn."),
        (1, "The wheel gave—one full turn for five points."),
        (1, "The wheel gave—one full turn on the leaderboard."),
        (1, "The wheel gave—one full turn to roll the dice."),
        (1, "The virtual wheel gave—one full turn."),
        (1, "Click “The wheel gave—one full turn.”"),
        (1, "Press the button labeled “The crank gave one full turn.”"),
        (1, "She looked at her level, then at her."),
        (1, "She lifted the level slowly."),
        (1, "She was carrying the level toward the workshop."),
        (1, "She set the level on the rail. She clicked to open a menu. He looked at her level."),
        (1, "She set the level on the rail. Her score went up. He looked at her level."),
        (1, "She set the level on the rail. He looked at the level on the screen."),
        (1, "She set the level on the rail. Click Look at the Level."),
        (1, "She set the level on the rail. She earned a bonus and checked the level."),
        (1, "He set the level on the rail. He reached the next level."),
        (1, "He saw the shivering bubble of the level on his phone."),
        (1, "She looked at the shivering bubble of the level on screen."),
        (1, "Click the shivering bubble of the level."),
        (1, "She set the level on the rail. Press Lift the Level."),
        (2, "He set the level on the rail. He unlocked a level. Then he lifted the level."),
        (1, "His tablet was showing a virtual shed. She saw the level."),
        (1, "She set the level on the rail. She was carrying the level toward the leaderboard."),
    ],
)
def test_lock_turns_and_following_a_measurement_tool(expected, text):
    check_prior_count(text, expected)
    assert len(control_words(text + " Press Save. End your turn.")) == len(control_words(text)) + 2


@pytest.mark.parametrize(
    "expected,text",
    [
        (1, "She set the level on the rail. She checked the level before playing through it."),
        (1, "She set the level on a bench. He looked at the level after playing through it."),
        (1, "She held a spirit level. She checked the level before playing it again."),
        (1, "She held a brass level. She checked the level before replaying it."),
        (1, "She held the level. She looked at the level, then played through it."),
        (1, "He put the level on the sill. He checked the level and began to play through it."),
        (1, "He set the level on the desk. She checked the level before playing through it again."),
        (1, "He set the level on the desk. She checked the level, then tried to beat it."),
        (1, "She placed the level on the rail. He checked the level before playing it."),
        (2, "He set the level on the desk. She checked the level before playing through it. Then she lifted the level."),
        (0, "She set the level on the rail. She checked the level before carrying it to the bench."),
        (0, "He put the level on the bench. He checked the level before playing his guitar."),
        (0, "He set the level on the rail. He checked the level and let the children play."),
        (0, "She set the level on the rail. She checked the level. She played through it later."),
        (0, "She used a quarter turn in the lock to release the bolt."),
        (0, "She used a half turn in the lock."),
        (0, "She uses one quarter turn inside the lock."),
        (0, "Using a half turn in its old lock, she loosened the catch."),
        (0, "He used a full turn in the lock to free the latch."),
        (0, "He used a quarter-turn in the lock to release the bolt."),
        (1, "She used her last turn in the lock."),
        (1, "She spent a turn in the lock."),
        (1, "She used a bonus turn in the lock."),
        (1, "She used the last half of her turn in the lock."),
        (1, "She spent half of her turn in the lock."),
        (1, "She used a quarter turn in the lock for ten points."),
        (1, "She used a half turn in the lock on the screen."),
        (1, "Click “She used a quarter turn in the lock.”"),
        (0, "The wheel gave one full turn to her right."),
        (0, "The wheel gave a full turn to her left."),
        (0, "He set the level on the bench. He checked the level before beating it with a hammer."),
        (0, "She set the level on the rail. She checked the level before playing it safe."),
        (0, "She set the level on the bench. She checked the level before playing it by ear."),
        (1, "The wheel gave one full turn to play."),
        (1, "The wheel gave one full turn for her to play."),
        (1, "The wheel gave one full turn to the next contestant."),
        (1, "The wheel gave one full turn to the blue team."),
        (0, "The wheel gave one full turn to one of its stops."),
        (0, "The wheel gave one full turn to one of the painted marks."),
        (1, "The wheel gave one full turn to one of them."),
        (1, "The wheel gave one full turn to one of the winners."),
        (1, "The wheel gave one full turn to each contestant."),
        (1, "Click Use a Quarter Turn in the lock."),
        (1, "She used a quarter turn in the lock to score three points."),
        (0, "She used a quarter turn in the lock to free the gear."),
        (0, "They used a half turn in a brass lock and the door came open."),
        (1, "The prize wheel gave one full turn to the winner to play again."),
        (1, "The wheel gave one full turn to her."),
        (1, "The wheel gave one full turn to Mara."),
        (1, "The wheel gave one full turn to the winner."),
        (1, "The prize wheel gave one full turn to the first participant."),
        (1, "The wheel gave one full turn to play again."),
        (1, "The wheel gave—one full turn for the winner."),
        (1, "The wheel gave one full turn to each of them."),
        (1, "The prize wheel gave a complete turn to the winning team."),
        (1, "The prize wheel gave a full turn so he could play again."),
        (0, "The wheel gave one full turn to the left."),
        (0, "The wheel gave one full turn to the right."),
        (0, "The wheel gave one full turn to release the catch."),
        (0, "The wheel gave—one full turn and stopped."),
        (0, "The wheel gave a full turn before it stopped."),
        (0, "The wheel gave one full turn to lift the gate."),
        (0, "The wheel gave one full turn as the musicians began to play."),
        (0, "The wheel gave—one full turn. The chain went slack."),
    ],
)
def test_gameplay_is_distinct_from_tool_use_and_rotation_units(expected, text):
    check_prior_count(text, expected)
    assert len(control_words(text + " Press Save. End your turn.")) == len(control_words(text)) + 2


@pytest.mark.parametrize(
    "expected,text",
    [
        (0, "The wheel gave one full turn to the right, and the music box began to play again."),
        (0, "The wheel gave one full turn and the musicians began to play again."),
        (0, "The wheel gave one full turn so the music box could play again."),
        (0, "The wheel gave one full turn to release the latch, and she heard the radio play again."),
        (0, "The wheel gave one full turn to play a tune."),
        (0, "The wheel gave one full turn so he could play the violin again."),
        (0, "The wheel gave one full turn so she could play another tune."),
        (0, "The wheel gave one full turn, and the organ began to play once more."),
        (1, "The wheel gave one full turn so he could play again."),
        (1, "The wheel gave one full turn so that Mara could play again."),
        (1, "The wheel gave one full turn to replay."),
        (1, "The wheel gave a complete turn to play once more."),
        (1, "The wheel gave one full turn, so the winner could play again."),
        (1, "The wheel gave one full turn to play another round."),
        (1, "The wheel gave one full turn to the winner, and the music box began to play again."),
    ],
)
def test_rotation_and_music_do_not_grant_another_move(expected, text):
    check_prior_count(text, expected)
    assert len(control_words(text + " Press Save. End your turn.")) == len(control_words(text)) + 2


@pytest.mark.parametrize(
    "expected,text",
    [
        (1, "The prize wheel gave one full turn so the winner could finally play again."),
        (1, "The wheel gave one full turn, so that Mara could now play once more."),
        (1, "The wheel gave one full turn so he could immediately replay."),
        (1, "The wheel gave a complete turn so they could finally play another round."),
        (1, "The wheel gave a full turn so the next contestant could still play."),
        (1, "The wheel gave a full turn so they could now safely play again."),
        (1, "The wheel gave one full turn so the winner could at last play again."),
        (1, "The wheel gave one full turn to finally play again."),
        (1, "The wheel gave one full turn so she could once again play."),
        (1, "The wheel gave one full turn so that he too could finally play again."),
        (0, "The wheel gave one full turn to the right, and the music box could finally play again."),
        (0, "The wheel gave one full turn so the music box could finally play again."),
        (0, "The wheel gave one full turn so that Mara could finally play the violin again."),
        (0, "The wheel gave one full turn so the winner could finally play another tune."),
        (0, "The wheel gave one full turn, so he could now hear the organ play again."),
        (0, "The wheel gave one full turn to finally play a tune."),
        (0, "The wheel gave one full turn so she could at last play another song."),
        (0, "The wheel gave one full turn before the quartet could safely play again."),
    ],
)
def test_adverbs_preserve_the_purpose_of_a_turn(expected, text):
    check_prior_count(text, expected)
    assert len(control_words(text + " Press Save. End your turn.")) == len(control_words(text)) + 2


@pytest.mark.parametrize(
    "expected,text",
    [
        (0, "The old man climbed the stair slowly, pausing on each turn to catch his breath."),
        (0, "She climbed the spiral staircase, stopping at every turn."),
        (0, "As he descended the stairs he paused on each turn to listen."),
        (0, "They walked up the steps and rested at each turn."),
        (1, "She paused on each turn to catch her breath."),
        (1, "They played chess by the stairs, pausing on each turn."),
        (1, "He climbed the stairs on screen, pausing on each turn."),
        (1, "She climbed the stairs, pausing on each turn to draw a card."),
        (1, "He climbed the stairs. On each turn he earned a point."),
        (1, "She climbed the stairs and spent each turn watching the door."),
        (1, "He climbed the stairs, pausing on his turn."),
        (0, "Three days to turn a notebook full of measurements into something a room full of people would believe."),
        (0, "They wanted to turn a pile of stones into a shelter."),
        (0, "She hoped to turn those notes into something useful."),
        (0, "They could turn their old house into a library."),
        (1, "She signed in to turn the bonus into a reward."),
        (1, "Try to turn a stack of cards into something useful."),
        (1, "He tried to turn a pile of stones into a bonus."),
        (1, "He tried to turn the points into something useful."),
        (1, "Your turn. A pile of stones fell into the water."),
        (1, "Click to turn a notebook full of measurements into something useful."),
        (0, "She looked up at the building she had come here to save."),
        (0, "This was the observatory they had returned to save."),
        (0, "He saw the old warehouse that he came to save."),
        (1, "She looked up at the building she had come here to save and quit."),
        (1, "He saw the building he had come to save to slot 3."),
        (1, "This was the file they had returned to save."),
        (1, "She saw the building and the document she had come here to save."),
        (0, "She needed to see the foundation level before she decided. The cellar, if it was safe."),
        (0, "The cracks reached down to the basement level."),
        (0, "Water had risen above the foundation level."),
        (1, "She completed the foundation level."),
        (1, "Select the basement level."),
        (1, "She unlocked the foundation level."),
        (1, "Tap the foundation level to start."),
        (1, "She replayed the basement level."),
        (1, "The foundation level grants a bonus."),
        (0, "Mara turned back to the doorframe, set her level against it once more, and began to measure."),
        (0, "She checked the beam, then placed the level against it."),
        (1, "She checked the score, then set the level against it."),
        (1, "She set the level against it."),
        (1, "The screen showed a beam. She set the level to hard."),
        (0, "The level was an old spirit level, its bubble sluggish and yellow."),
        (0, "Her level was a carpenter's level."),
        (0, "The level is a laser level."),
        (1, "She completed the level. It was a spirit level."),
        (1, "The level was a bonus."),
        (0, "She fetched the level again and laid it along the sill. The bubble crept left."),
        (0, "He fetched his level and placed it on the frame."),
        (1, "He fetched the level again and played it."),
        (1, "She fetched the level again and laid it along the score bar."),
        (0, "She held a spirit level. She turned back to the level and made a note in the notebook."),
        (1, "She turned back to the level and made a note in the notebook."),
        (1, "She held a spirit level. She turned back to the level and played it."),
        (1, "She held a spirit level. She opened a menu. She turned back to the level and made a note."),
        (0, "She left the level in the shed. Neither man spoke as the level settled, true and steady, between them."),
        (0, "He held a brass level. The level settled."),
        (1, "The level settled, true and steady, between them."),
        (1, "She left the level in the shed. Her score rose. The level settled."),
        (1, "He held a brass level. The level settled after he beat it."),
    ],
)
def test_story_phrases_keep_physical_meanings_local(expected, text):
    check_prior_count(text, expected)
    assert len(control_words(text + " Press Save. End your turn.")) == len(control_words(text)) + 2


@pytest.mark.parametrize("interruption", ["", "She opened the menu. ", "The score rose. "])
def test_instrument_reference_between_paragraphs(interruption):
    text = (
        "The level was an old spirit level, its bubble sluggish and yellow.\n\n"
        + "The wind pressed against the window. " * 44
        + interruption
        + "She turned back to the level and made a note in the notebook."
    )
    check_prior_count(text, int(bool(interruption)))


@pytest.mark.parametrize(
    "expected,text",
    [
        (1, "She wanted to turn a stone into five extra tokens."),
        (1, "They hoped to turn a stone into a new token."),
        (1, "He tried to turn the stone into a free bonus."),
        (1, "She hoped to turn her old cards into two new action points."),
        (1, "She tried to turn the survey points into ten bonus tokens."),
        (1, "He tried to turn it into a rare reward."),
        (1, "She wanted to turn a pebble into three new gold tokens."),
        (1, "She wanted to turn a stone into 25 bonus points."),
        (1, "He tried to turn his accumulated points into a map."),
        (1, "She tried to turn a stone into tokens."),
        (1, "She wanted to turn the tokens into a reward."),
        (1, "They wanted to turn her notes into two extra moves."),
        (1, "Click to turn the survey points into a map."),
        (1, "She wanted to turn an old card into a free move."),
        (1, "She tried to turn a pile of stones into a bonus card."),
        (1, "He tried to turn the cards into a collage for ten points."),
        (0, "She tried to turn the survey points into a map."),
        (0, "You can turn the old cards into a collage."),
        (0, "She wanted to turn the reference points into a diagram."),
        (0, "They planned to turn the cards into a paper collage."),
        (0, "She hoped to turn her old Christmas cards into a scrapbook."),
        (0, "She tried to turn the index cards into a catalogue."),
        (0, "They could turn an old map into a set of postcards."),
        (0, "He hoped to turn the list into a set of survey points."),
        (0, "He wanted to turn the wood into a token of gratitude."),
        (0, "She tried to turn those notes into a musical score."),
        (0, "He wanted to turn a pile of stones into a shelter and mark survey points on a map."),
        (0, "She tried to turn the cloth into a bag for cards."),
        (0, "She tried to turn the survey points into a map. Her brother won five points."),
        (0, "She tried to turn the cloth into a bag. The next chapter was about tokens."),
        (1, "She tried to turn the survey points into a map. End your turn."),
        (0, "She tried to turn a greeting card into a bookmark."),
    ],
)
def test_conversion_distinguishes_game_resources_from_ordinary_objects(expected, text):
    check_prior_count(text, expected)
    assert len(control_words(text + " Press Save. End your turn.")) == len(control_words(text)) + 2


@pytest.mark.parametrize(
    "expected,text",
    [
        (0, "She wanted to turn the barn into a studio where she taught dance moves."),
        (0, "They could turn the barn into a studio that hosted dance classes and taught new moves."),
        (0, "They wanted to turn the house into a museum that displayed old cards."),
        (0, "She wanted to turn the barn into a studio which taught dance moves."),
        (0, "He planned to turn a loft into a workshop in which he repaired cards."),
        (0, "She wanted to turn a photo into a painting she titled Four Points."),
        (0, "He planned to turn the hall into a studio so they could teach dance moves."),
        (0, "She wanted to turn a room into a studio because dancers need space for their moves."),
        (0, "They hoped to turn the hall into a club where neighbors exchanged cards."),
        (0, "She tried to turn a book into a play whose title was Seven Points."),
        (0, "She wanted to turn the barn into a studio where light moves."),
        (0, "He wanted to turn the shed into a library with old cards."),
        (0, "She wanted to turn the loft into a studio for rehearsing dance moves."),
        (0, "He planned to turn an attic into an office after moving the index cards."),
        (0, "He planned to turn an attic into an office after packing the cards."),
        # An unqualified card move is still a separate gameplay cue.
        (1, "He planned to turn an attic into an office after moving the cards."),
        (0, "She tried to turn the barn into a studio where they put survey points on maps."),
        (0, "She tried to turn her notes into a song. She knew the next moves."),
        (1, "She planned to turn the barn into a studio where she earned ten points."),
        (1, "She wanted to turn the barn into a studio where she drew a card."),
        (1, "She planned to turn the barn into a studio where he rolled the dice."),
        (1, "She wanted to turn the barn into a studio that granted five points."),
        (1, "She tried to turn the pebble into a pair of extra tokens which he could use."),
        (1, "The child wanted to turn the key into five extra moves before midnight."),
        (1, "They tried to turn a stone into a new token that glowed."),
        (1, "She hoped to turn a stone into five extra tokens where she trained."),
        (1, "She tried to turn the barn into a studio where she taught dance moves. Press Save."),
    ],
)
def test_conversion_ends_at_the_result_not_the_next_clause(expected, text):
    check_prior_count(text, expected)
    assert len(control_words(text + " Press Save. End your turn.")) == len(control_words(text)) + 2


@pytest.mark.parametrize(
    "expected,text",
    [
        (1, "She wanted to turn the stone into a pile of the tokens."),
        (1, "She wanted to turn the stone into a bag of her tokens."),
        (1, "He wanted to turn a pebble into a stack of his bonus cards."),
        (1, "They tried to turn the stone into a portion of their remaining points."),
        (1, "She wanted to turn a stone into a pile of these new tokens."),
        (1, "The mayor wanted to turn a rock into one of those free rewards."),
        (1, "She planned to turn the stone into two of her five extra tokens."),
        (1, "She wanted to turn it into a bag of 25 tokens."),
        (1, "She tried to turn the stone into a collection of all the tokens."),
        (1, "We can turn a stone into one of our opponent's tokens."),
        (1, "You can turn an old map into a pile of the new gold tokens if you wait."),
        (1, "He planned to turn a rock into a small pile of her remaining bonus tokens."),
        (1, "He wanted to turn a rock into a pile of the tokens that she collected."),
        (1, "She hoped to turn a stone into one of the 25 tokens."),
        (1, "He tried to turn a bag of 25 tokens into a map."),
        (1, "She wanted to turn the barn into a copy of her old studio where she earned five points."),
        (0, "He could turn his field notes into a map of the survey points."),
        (0, "She planned to turn the barn into a copy of her studio where she taught dance moves."),
        (0, "She decided to turn the barn into one of the studios which taught the new moves."),
        (0, "He hoped to turn a sketch into a map of her reference points."),
        (0, "They wanted to turn the stones into a pair of the garden ornaments."),
        (0, "She wanted to turn the cloth into a bag of her own for carrying cards."),
        (0, "She tried to turn a gift into a token of her gratitude."),
        (0, "He tried to turn a notebook into a list of the names of those who visited."),
        (0, "She tried to turn her diary into a record of the winter when she collected postcards."),
        (0, "She wanted to turn the barn into a studio where one of the boys demonstrated dance moves."),
        (1, "She wanted to turn the barn into a studio where one of the boys demonstrated dance moves. End your turn."),
    ],
)
def test_conversion_keeps_the_complete_of_phrase(expected, text):
    check_prior_count(text, expected)
    assert len(control_words(text + " Press Save. End your turn.")) == len(control_words(text)) + 2


@pytest.mark.parametrize(
    "expected,text",
    [
        (0, "She wanted to turn her notes into a record of the dance moves."),
        (0, "She wanted to turn her notes into a record of her dance moves."),
        (0, "He could turn the dance moves into a short film."),
        (0, "They hoped to turn the list into a series of ballet moves."),
        (0, "He planned to turn his sketch into a chart of their dance moves."),
        (0, "They wanted to turn the old dance moves into something new."),
        (0, "She tried to turn a passage into three dance moves."),
        (0, "She decided to turn her notes into a list of the new dance moves."),
        (0, "She wanted to turn the steps into a series of martial arts moves."),
        (0, "She wanted to turn her notes into a record of the dance moves where they practiced."),
        (1, "She wanted to turn her dance moves into five extra tokens."),
        (1, "He tried to turn the dance moves into two bonus points."),
        (1, "She wanted to turn the tokens into a list of the dance moves."),
        (1, "She tried to turn the dance moves into a new reward."),
        (1, "She wanted to turn her notes into a record of her dance moves for ten points."),
        (1, "Click to turn the dance moves into a short film."),
        (1, "He wanted to turn his notes into a record of the remaining moves."),
        (1, "She wanted to turn her notes into a record of her extra moves."),
        (1, "She wanted to turn the stone into a pile of her tokens."),
        (1, "She wanted to turn the stone into a pile of the tokens."),
        (1, "She hoped to turn the dance moves into a film. End your turn."),
    ],
)
def test_dance_moves_and_game_resources_are_checked_independently(expected, text):
    check_prior_count(text, expected)
    assert len(control_words(text + " Press Save. End your turn.")) == len(control_words(text)) + 2


@pytest.mark.parametrize(
    "text",
    [
        "The offer goes to the man who wants to turn this place into a café.",
        "They want to turn this place into a cafe\u0301.",
        "The owner hopes to turn the café into a bakery.",
        "They will turn the façade into a mural.",
        "She could turn the old room into a crêperie.",
        "The baker hoped to turn the dough into a dozen éclairs.",
        "She hoped to turn the building into a café where they played cards.",
        "They could turn the room into a café for card players.",
        "She put down the brass level, its bubble resting a hair from center. "
        "The level said otherwise. The level's bubble drifted, then settled. "
        "She looked at the level one more time. The bubble held. "
        "She lifted the level, wiped grit from its base, and set it down again.",
        "The level’s bubble drifted. He looked at the level again. Its bubble held. He lifted the level.",
        "Mara set the level on the stone sill. The woman looked at the seam, then at Mara's level.",
        "Mara set the level on the stone sill. He glanced at Mara’s level.",
        "The carpenter held a spirit level. She looked at the wood, then at his level.",
    ],
)
def test_ordinary_accented_words_and_instrument_references(text):
    result = quick_validate_story(text, language="en")
    assert result.passed and "ambiguous_meta_word" in result.warnings
    with_controls = quick_validate_story(text + " Click End Turn. Choose the next level.", language="en")
    assert len(with_controls.repair_spans) == 2


@pytest.mark.parametrize(
    "text",
    [
        "Click to turn this place into a café.",
        "He could turn the café into a bonus.",
        "The rules let her turn the tokens into a café.",
        "They could turn a ring into a café token.",
        "They could turn a ring into a cafe\u0301 token.",
        "She could turn the café into a bag of gold tokens.",
        "He could turn this place into a café to earn five points.",
        "She looked at the seam, then at Mara's level.",
        "Mara held a spirit level. She looked at Mara's level on the screen.",
        "He held a spirit level. She looked at the player's level.",
        "He held a spirit level. She checked her score, then glanced at Mara's level.",
        "He held a spirit level. She looked at the seam, then at Mara's level and played through it.",
        "He held a spirit level. She clicked Look at Mara's Level.",
        "The level's bubble drifted. She looked at the level again. The score rose. She lifted the level.",
        "She held a spirit level. She looked at the level again. The bubble held. She played through the level.",
    ],
)
def test_conversion_and_playable_levels_retain_evidence(text):
    result = quick_validate_story(text, language="en")
    assert result.repair_spans or "ambiguous_meta_word" in result.warnings
    if text.startswith("Click"):
        assert result.repair_spans

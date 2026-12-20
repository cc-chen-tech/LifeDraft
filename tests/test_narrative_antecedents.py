"""Instrument and movement references from the drafts, plus counterexamples."""

import pytest

from src.ai.quick_validator import QuickValidator, quick_validate_story

pytestmark = pytest.mark.unit


def hits(text):
    return QuickValidator()._check_forbidden_words(text, "en")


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
    assert hits(text) == []
    assert quick_validate_story(text, language="en").passed
    for commands in ("Select Level. End your turn.", "Click New Game. Press Save."):
        assert len(hits(text + " " + commands)) == 2
        assert len(hits(commands + " " + text)) == 2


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
    assert hits(text)
    assert not quick_validate_story(text, language="en").passed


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
    assert not hits(text)
    assert len(hits(text + " Click End Turn.")) == 1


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
def test_match_and_display_signals_override_weak_references(text):
    assert hits(text)
    assert not quick_validate_story(text, language="en").passed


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
    assert not hits(scene)
    assert len(hits(scene + " End your turn.")) == 1
    assert hits("Click " + scene)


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
    assert hits(scene)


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
    assert hits(scene)


@pytest.mark.parametrize(
    "scene",
    [
        "She closed the app. Outside she climbed the stairs. She took the first turn in the dark stairwell.",
        "The screen showed a road. Outside she counted each turn as she climbed the stairs.",
        "The wheel began to turn. A ten-point score appeared on the screen.",
    ],
)
def test_an_independent_physical_location_does_not_inherit_the_display(scene):
    assert not hits(scene)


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
    assert hits(scene)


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
    assert not hits(scene)
    assert len(hits(scene + " Click End Turn.")) == 1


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
    assert hits(scene)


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
    assert not hits(scene)
    assert len(hits(scene + ' Press Save. End your turn.')) == 2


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
    assert len(hits(text)) == 1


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
    assert len(hits(text)) == expected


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
    assert not hits(text)
    assert len(hits(text + " Press Save. End your turn.")) == 2

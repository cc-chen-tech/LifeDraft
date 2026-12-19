"""Keep ordinary tools and movement while checking each command in the same draft."""

import pytest

from src.ai.quick_validator import QuickValidator, quick_validate_story

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "text",
    [
        "She measured the dome's drift with a borrowed level and a notebook.",
        "She checked the sill using a borrowed level.",
        "She checked the doorjamb with a level.",
        "He inspected the window sill using his level.",
        "She measured the sill with a level and marked it in pencil.",
        "They packed a borrowed level and a measuring tape.",
        "He checked the slope with a spirit level.",
        "She packed a bubble level and a tape measure.",
        "He set a carpenter’s level on the bench.",
        "Her surveyor's level was broken.",
        "They laid a laser level across the rail.",
        '"Then turn it by hand and let me see."',
        "Turn them manually before you start the motor.",
        "Please turn it with both hands.",
        "The gears turn by hand.",
        "The ring won't turn. The ring is supposed to turn.",
        "The metal rings were designed to turn slowly.",
        "The brass wheel was meant to turn freely.",
        "It is supposed to turn.",
        "The shaft is not supposed to turn.",
        "The ring was never meant to turn.",
        "The motor was designed to turn.",
        "Only after a click could she turn it by hand.",
        "“One more turn,” she said on the staircase, holding the rail.",
        'The stairwell waited above her, dark and patient.\n\n"One more turn," she said.',
        "The spiral staircase rose in the dark. “One more turn,” he whispered.",
        "There were still steps ahead. ‘One more turn,’ she muttered.",
        "“I've been up here three days with a level and a notebook, and that's the whole of it.”",
        "That's a decision for the person holding the level, not for me.",
        "The workbench held a few survivors: a brass level, a tin of dried-out grease, and a ledger.",
        "The carpenter carried a level and a measuring tape.",
        "They packed a level and two pencils.",
        "He put down his level and a ruler.",
        "Her father held the wooden level against the door.",
        "She was holding a level in one hand and a tape measure in the other.",
        "The workbench held a steel level and a box of nails.",
        "The key fit the lock with a stiff turn.",
        "He gave the brass handle a slow turn.",
        "The lock opened with a single firm turn.",
        "The valve came free with one hard turn.",
        "One turn of the crank, and the whole thing moves a hair's width.",
        "Every turn of the wheel raised the gate an inch.",
        "A full turn of the brass key opened the door.",
        "Another turn of the handle brought the bucket up.",
        "They gave the dial one more turn.",
        "“You’ll not turn it from the ground floor.”",
        "“You'll never turn it from down here.”",
        "“She'd barely turn in her sleep,” he said.",
        "They’ll turn at the next junction.",
        "The wheel is stuck but it'll still turn if you push.",
        "“A vote to decide whether it’s worth the money to save it.”",
        "It was worth the effort to save it.",
        "They raised enough money to save it.",
        "She spent the money to save it.",
        "The repairs were costly. Was it worth the trouble to save it?",
    ],
)
def test_physical_meaning_keeps_ordinary_words_local_to_the_occurrence(text):
    validator = QuickValidator()
    assert not validator._check_forbidden_words(text, "en")
    assert quick_validate_story(text, language="en").passed
    for label in ("Press Save.", "End your turn.", "Click Next Level."):
        assert len(validator._check_forbidden_words(f"{text} {label}", "en")) == 1
        assert len(validator._check_forbidden_words(f"{label} {text}", "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "Choose a level.",
        "Select the borrowed level.",
        "Click Borrowed Level.",
        "Tap the Spirit Level.",
        "Select a bubble level.",
        "Choose the button labeled 'Measure with a borrowed level'.",
        "Press Use a spirit level.",
        "She reached the next level.",
        "He unlocked a borrowed level.",
        "She earned a spirit level up.",
        "They started with a level.",
        "Click Check the sill with a level.",
        "Press the button marked Use their borrowed level.",
        "Select Pack a borrowed level.",
        "Choose a new level with a bonus.",
        "Click Could she turn it by hand?",
        "They played a borrowed level.",
        "She measured the shelf with a borrowed level 3.",
        "Click Then turn it by hand.",
        "Press the button marked “Turn it with both hands”.",
        "Tap Turn manually.",
        "Click The ring is supposed to turn.",
        "Select The brass wheel was meant to turn.",
        "Click Turn it by hand.",
        "Wait for your turn by hand.",
        "End your turn manually.",
        "It was her turn to roll the dice.",
        "The ring is supposed to turn 3.",
        "The ring is supposed to turn three.",
        "The ring is supposed to turn. On your turn roll the dice.",
        '"One more turn," she said.',
        "On the stairs they bought one more turn.",
        'The stairwell waited above. "One more turn," she said, and rolled the dice.',
        'He stood on the stairs. "One more turn," he said, claiming a bonus.',
        'On the stairs she read the command. Click "One more turn," she said.',
        'The staircase was dark. "One more turn."',
        'The staircase was dark. "Your turn," he said.',
        'He played chess on the stairs. "One more turn," she said.',
        'The staircase rose ahead. “One more turn,” she said before moving her pawn.',
        'The stairs led to the card table. "One more turn," she whispered.',
        'The staircase was dark. "One more turn," she asked, shuffling her cards.',
        'They were playing dice on the stairs. "One more turn," she said.',
        'The stairs creaked. "One more turn," flashed the screen.',
        'A staircase rose behind him. "One more turn," she said. End your turn.',
        "Select a brass level.",
        "Click Holding the level.",
        "Click Hold the brass level.",
        "Press the button labeled “Carry a level and a notebook”.",
        "Choose Pack a level and a ruler.",
        "Tap on the icon labeled Next Use a level and a measuring tape.",
        "Choose the person holding the level.",
        "She gained a brass level.",
        "He reached the brass level.",
        "They unlocked a steel level.",
        "He completed a level and a notebook appeared.",
        "Start the level and a notebook will appear.",
        "He was holding the level 5 badge.",
        "She was holding the level up button.",
        "He started with a level and a bonus.",
        "Click With a stiff turn.",
        "Choose A stiff turn.",
        "Press Give the handle a slow turn.",
        "Click the button marked “One turn of the brass key”.",
        "Press One turn of the crank.",
        "Tap the icon labeled Every turn of the wheel.",
        "Pick up the key and skip one turn of the crank.",
        "He spent a full turn of the wheel.",
        "On her last turn of the wheel she rolled the dice.",
        "They took a bonus turn of the wheel.",
        "They gave the dial one more turn and claimed the bonus.",
        "The lock opened with a stiff turn 3.",
        "Click You’ll not turn it from the ground floor.",
        "Select the icon marked They’ll turn at the junction.",
        "Press It'll still turn.",
        "They'll turn three.",
        "She’d turn 3.",
        "“You’ll not turn the key.” End your turn.",
        "It is worth the money to save it to disk.",
        "It was worth the effort to save it as a file.",
        "She spent the money to save it and quit.",
        "Click It’s worth the money to save it.",
        "Press Worth the effort to save it.",
        "Select the button labeled “Was it worth the trouble to save it?”",
        "Click Raise enough money to save it.",
        "Save it.",
        "She decided to save it.",
    ],
)
def test_tool_and_motion_exceptions_do_not_override_gameplay_or_controls(text):
    hits = QuickValidator()._check_forbidden_words(text, "en")
    assert len(hits) == 1, hits


@pytest.mark.parametrize(
    "label",
    [
        "One turn of the crank",
        "She’d barely turn in time",
        "Hold the level",
        "Save your breath",
        "Load the van",
        "Restart the engine",
    ],
)
@pytest.mark.parametrize("prefix", ["Click First", "Press Next,", "Choose the button labeled Please"])
@pytest.mark.parametrize("quotes", ['""', "“”", "''", "‘’"])
def test_step_before_a_quoted_control_still_marks_the_action_as_ui(label, prefix, quotes):
    validator = QuickValidator()
    control = f"{prefix} {quotes[0]}{label}{quotes[1]}."
    narrative = f"{prefix} {quotes[0]}Continue{quotes[1]}. {label}."
    assert len(validator._check_forbidden_words(control, "en")) == 1
    assert not validator._check_forbidden_words(narrative, "en")

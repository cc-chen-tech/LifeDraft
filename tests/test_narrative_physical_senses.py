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
    ],
)
def test_tool_and_motion_exceptions_do_not_override_gameplay_or_controls(text):
    hits = QuickValidator()._check_forbidden_words(text, "en")
    assert len(hits) == 1, hits

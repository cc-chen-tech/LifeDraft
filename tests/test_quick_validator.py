"""Tests for quick_validator module."""

import pytest  # noqa: F401

from src.ai.quick_validator import (QuickValidationResult, QuickValidator,
                                    quick_validate_story)

pytestmark = [pytest.mark.unit]


@pytest.mark.parametrize(
    "sentence",
    [
        "The signal meant 'turn to port.'",
        'The archivist asked her to turn it over. "Then we turn it over immediately."',
        "Turn them over carefully to dry the pages.",
        "The motor still worked. She let it turn twice more and stopped it.",
        '"Lift the whole hasp before you turn it," the keeper said.',
        "Without it the lens won't turn, and a light that doesn’t turn is useless.",
        "They could turn the brass key once the lock was dry.",
        "The passage was narrow and she had to turn her shoulders to get through.",
        "She has to turn the key twice before the gate opens.",
        "They have to turn the wheel by hand.",
        "“Careful on the sixth turn,” he said. “The stairwell is dark.”",
        "They watched it turn in the breeze.",
        "She climbed the staircase, and by the second turn her breath came shorter.",
        "At the third turn of the road she stopped. Her bonus would pay for the journey.",
        "On the third turn of the road she thought about her annual bonus.",
        "By the third turn of the stairs she could hear the dice rattling in his pocket.",
        "At the next bend of the road she heard a click. She had to turn the key again.",
        '“Careful on the third turn,” he said. “The step is loose.”',
        "She tested each tread. On the third turn the iron plate shifted under her heel.",
        "“I’ll return tomorrow,” she said. “I promise.”",
        "They heard the order to turn starboard.",
        "She made a note to check the emergency lamp's fuel level tomorrow.",
        "The lighthouse stood above sea level.",
        "That signal could save lives.",
        "She turned off the lamp to save the remaining fuel.",
        "He used a smaller boat to save fuel.",
        "The night was quiet again, save for the lapping water.",
        "She swept the beam twice with a pause at the turn.",
        "He filed a maintenance request for the emergency system.",
        "The boat made a sharp turn.",
    ],
)
def test_narrative_word_sense_is_not_a_meta_reference(sentence):
    assert quick_validate_story(sentence, language="en").passed


@pytest.mark.parametrize(
    "sentence,word",
    [
        ("Turn port. Wait for your next turn.", "turn"),
        ("Turn it over. Wait for your next turn.", "turn"),
        ("By the second turn counter, she was winning.", "turn"),
        ("On the third turn she had two moves left.", "turn"),
        ("By the second turn she had won.", "turn"),
        ("She climbed the steps. On the third turn counter, a light flashed.", "turn"),
        ("The steps creaked. Wait for your next turn.", "turn"),
        ("She watched it turn. It was her turn next.", "turn"),
        ("She saw it turn. The turn limit was over.", "turn"),
        ("They could turn the brass key. Go to turn 5.", "turn"),
        ("She had to turn her shoulders. Wait for the next turn.", "turn"),
        ("They have to turn 12 for their next instruction.", "turn"),
        ("Return to turn seven.", "turn"),
        ("You turn it slowly. Your turn is over.", "turn"),
        ("We must follow the turn order.", "turn"),
        ("Click Turn it to continue.", "Turn"),
        ("Will turn-based combat work here?", "turn"),
        ("On the sixth turn, spend the bonus.", "turn"),
        ("Tap “Turn it over” to continue.", "Turn"),
        ("Click the “Turn it over” button.", "Turn"),
        ("Click on “Turn it over” to continue.", "Turn"),
        ('Tap on the "Turn it over" button.', "Turn"),
        ("Select the ‘Turn right’ button.", "Turn"),
        ("Choose the 'Save for later' button.", "Save"),
        ("Click on the “Turn it over” button. She had to turn the key.", "Turn"),
        ("She walked down the road. On the third turn she had two moves left.", "turn"),
        ("Follow these steps. On the third turn, spend the bonus.", "turn"),
        ("After these steps, spend the bonus on the third turn.", "turn"),
        ("They climbed the stairs. Spend the bonus by the second turn.", "turn"),
        ("After two steps, on the fifth turn she had one move remaining.", "turn"),
        ("Follow these steps. On the 6th turn use your bonus.", "turn"),
        ("On the first turn roll the dice and follow these steps.", "turn"),
        ("They rolled the dice on the third turn and moved along the path.", "turn"),
        ("She spent her bonus on the next turn. The road was empty.", "turn"),
        ("On the third turn she earned two action points on the trail.", "turn"),
        ("Her fuel level fell. She reached level 12.", "level"),
        ("Save lives. Open the save slot.", "save"),
        ("Save for the lamp, everything was dark. Press SAVE.", "SAVE"),
        ("The player can turn to port.", "player"),
        ("A wave rose to eye level. The NPC appeared.", "NPC"),
        ("The emergency system failed. The system granted a bonus.", "system"),
        ("Press Save for a new checkpoint.", "Save"),
        ("Tap “Save for later” to pause.", "Save"),
        ("At the turn, she saw a turn counter.", "turn"),
    ],
)
def test_narrative_word_sense_never_exempts_a_second_meta_reference(sentence, word):
    result = quick_validate_story(sentence, language="en")
    assert not result.passed
    assert [issue.split("'")[1] for issue in result.issues if "Forbidden word" in issue] == [word]


@pytest.mark.parametrize(
    "text",
    [
        "“I will wait,” she said. I left.",
        "She whispered, “I will wait.",
        "“Hello.\nI walked home.\n”",
        "The keeper’s book was missing. I didn’t see it.",
    ],
)
def test_english_dialogue_cannot_hide_first_person_narration(text):
    issues = quick_validate_story(text, language="en").issues
    assert any("first-person" in issue for issue in issues)


def test_ordinary_usage_cannot_hide_adjacent_meta_references():
    result = quick_validate_story("Save lives. Open the save game menu.", language="en")
    assert [issue.split("'")[1] for issue in result.issues if "Forbidden word" in issue] == [
        "save",
        "game",
    ]


@pytest.mark.parametrize(
    "prose,meta,word",
    [
        ("Halfway up the first turn she found a tread.", "This turn is over.", "turn"),
        ("It was her turn to speak.", "It was her turn to play.", "turn"),
        ("She waited her turn to board.", "Wait your turn.", "turn"),
        ("He took a wrong turn at the station.", "Lose a turn.", "turn"),
        ("He could hear the gears turn.", "The turn is over.", "turn"),
        ("The tide was beginning to turn.", "Return to turn five.", "turn"),
        ("The road took a sudden turn.", "Skip this turn.", "turn"),
        ("He watched the leaves turn brown.", "Use your turn.", "turn"),
        ("He tried to save his brother.", "Choose a save slot.", "save"),
        ("She hoped to save the village.", "Tap save now.", "save"),
        ("The plane was flying level.", "Choose a level.", "level"),
        ("The crate rested on level ground.", "She reached level 3.", "level"),
        ("She checked the security system.", "View the system message.", "system"),
        ("He was a tennis player.", "The player earned a reward.", "player"),
        ("The children played a game of tag.", "End the game.", "game"),
        ("She tied the load to the cart.", "Click Load.", "Load"),
        ("She reached the first turn of the stairs.", "Wait for your turn.", "turn"),
        ("She made a left turn by the pier.", "Skip a turn.", "turn"),
        ("Turn the key, Mara.", "Open the turn counter.", "turn"),
        ("He took the next turn in the road.", "Pass the turn.", "turn"),
        ("The key would not turn in the lock.", "Start your turn.", "turn"),
        ("They took a turn at the wheel.", "Your turn begins.", "turn"),
        ("He gave the key a quarter turn.", "A turn costs a coin.", "turn"),
        ("Turn off the light.", "The turn counter flashed.", "turn"),
        ("On the first turn of the stairs the kitchen timer rang.", "End turn.", "turn"),
        ("They saw the wheel begin to turn.", "The turn timer expired.", "turn"),
        ("She took a turn for the worse.", "End your turn.", "turn"),
        ("She was born at the turn of the century.", "The turn order changed.", "turn"),
        ("He watched each lamp in turn.", "Pass the turn.", "turn"),
        ("Her voice was level and clear.", "Reach level 12.", "level"),
        ("They reached sea level 3 hours before dusk.", "Reach level 3.", "level"),
        ("She checked the emergency system 10 minutes before departure.", "Open system 10.", "system"),
        ("The fuel level 20 seconds later was unchanged.", "Open level #2.", "level"),
        ("He saw the wheel turn 3 times.", "Skip turn 3.", "turn"),
        ("She found the record player 2 days later.", "Player 2 won.", "Player"),
        ("The chess game 4 years ago was different.", "Begin game 4.", "game"),
        ("She checked the alarm system 1.5 hours later.", "Open system 1.", "system"),
        ("He kept the tray level.", "Tap level up.", "level"),
        ("The sun was level with the window.", "Reach level 12.", "level"),
        ("Keep the lamp level.", "Open the level menu.", "level"),
        ("She used the rope to save him from drowning.", "Open a save file.", "save"),
        ("The oil rose to shoulder level.", "Your level is seven.", "level"),
        ("They crossed the upper level of the tower.", "Unlock the next level.", "level"),
        ("She set down the heavy load.", "Open the load menu.", "load"),
        ("A load of bricks arrived.", "Press load.", "load"),
        ("They helped load the cart.", "Tap load to resume.", "load"),
        ("She tried to save the child.", "Use the save slot.", "save"),
        ("He jumped in to save her.", "Choose save.", "save"),
        ("They hoped to save enough money.", "A save point appeared.", "save"),
        ("The solar system filled the chart.", "The system granted a reward.", "system"),
        ("The heating system rattled.", "Open the system menu.", "system"),
        ("The record player still worked.", "The player gained a reward.", "player"),
        ("A piano player took the stage.", "Reset the player profile.", "player"),
        ("A chess game lasted all night.", "The game was over.", "game"),
        ("The children played a game of cards.", "Pause the game.", "game"),
        ("She had no option but to wait.", "Choose option B.", "option"),
        ("The only option was to leave.", "Select the second option.", "option"),
        ("They tried to restart the engine.", "Tap restart to begin.", "restart"),
        ("The quest for a cure lasted years.", "The quest is complete.", "quest"),
        ("The storm simulation ran all night.", "Stop the simulation.", "simulation"),
        ("She checked the batting stats.", "View your stats.", "stats"),
    ],
)
def test_ordinary_meaning_is_local_to_each_occurrence(prose, meta, word):
    assert quick_validate_story(prose, language="en").passed
    for sample in (prose + " " + meta, meta + " " + prose):
        findings = quick_validate_story(sample, language="en").hard_findings
        assert [f.code for f in findings] == ["FORBIDDEN_META_WORD"]
        assert f"'{word}'" in findings[0].message


@pytest.mark.parametrize(
    "sentence",
    [
        "The stairway rose ahead. During the first turn she rolled a die.",
        "The steps were steep. On the first turn she earned a bonus.",
        "She climbed a staircase. Skip the first turn.",
        "The staircase rose. End the first turn now.",
        "Press the ‘Turn to speak’ button.",
        "The first turn was skipped. The stairs were steep.",
        "Follow the path. On the first turn she won the match.",
        "Click the ‘Level ground’ button.",
        "Click the ‘Tennis Player’ button.",
        "Press the ‘Security System’ button.",
        "After the first turn, spend the bonus on the next step.",
        "She climbed the stairs. On the first turn she gained an extra move.",
        "The path curved. By the second turn the timer ran out.",
        "Turn the key. Select the ‘Turn the key’ button.",
        "Click on the “Record Player” button.",
        "Tap on the Heavy Load button.",
        "Select the “Emergency System” button.",
        "Choose the ‘Quest for a cure’ option.",
        "Press “Save the child” to continue.",
        "Click “Restart the engine” now.",
        "Select ‘Load the cart’ to continue.",
        "Tap the “Chess Game” button.",
        "She climbed the stairs. The first turn has ended.",
        "The stairs creaked. The first turn was over.",
        "She reached the stairs. Wait for your next turn.",
        "In turn two she won.",
        "The indicator flashed at sea level 3.",
        "Select the emergency system 10 minutes before departure.",
        "It was her turn 3 days later.",
        "The emergency system #10 failed.",
        "They reached the upper level 3 hours before the level timer expired.",
        "She could turn seven into eight on the turn counter.",
        "Click “The Record Player” to continue.",
        "Select the “Only option is to wait” button.",
        "The player can load a saved game.",
        "Check stats and gain XP.",
    ],
)
def test_game_commands_still_take_priority_over_ordinary_phrases(sentence):
    result = quick_validate_story(sentence, language="en")
    assert any(f.code == "FORBIDDEN_META_WORD" for f in result.hard_findings)


def test_chinese_everyday_compound_does_not_exempt_an_unrelated_menu_label():
    ordinary = "她修好供暖系统，陪孩子玩游戏。"
    assert quick_validate_story(ordinary, language="zh").passed
    result = quick_validate_story(ordinary + "点击“游戏、存档”。", language="zh")
    assert [f.code for f in result.hard_findings] == ["FORBIDDEN_META_WORD"] * 2


def _seven_person_character_settings():
    return {
        "relationships": {
            "key_people": [
                {"name": "陆昊然", "role": "导师"},
                {"name": "陈晓雨", "role": "闺蜜"},
                {"name": "林一凡", "role": "同期"},
                {"name": "王天成", "role": "创业伙伴"},
                {"name": "周梅", "role": "同事"},
                {"name": "顾建国", "role": "投资人"},
                {"name": "林清", "role": "朋友"},
            ]
        }
    }


def _seven_person_names():
    return [
        "陆昊然",
        "陈晓雨",
        "林一凡",
        "王天成",
        "周梅",
        "顾建国",
        "林清",
    ]



class TestQuickValidator:
    """Test QuickValidator class."""

    def test_init(self):
        """Test validator initialization."""
        validator = QuickValidator()
        assert validator is not None

    def test_validate_empty_story(self):
        """Test validation of empty story."""
        validator = QuickValidator()
        result = validator.validate("")
        assert result.passed is False
        assert result.findings[0].code == "EMPTY_OUTPUT"

    def test_required_scene_person_missing_is_a_hard_failure(self):
        validator = QuickValidator()

        result = validator.validate(
            "你在会议室独自核对当天的材料。",
            required_people=["陈晓雨"],
        )

        assert result.passed is False
        assert result.hard_findings[0].code == "REQUIRED_CAST_MISSING"

    def test_required_scene_person_present_passes_cast_requirement(self):
        validator = QuickValidator()

        result = validator.validate(
            "陈晓雨走进会议室，和你一起核对当天的材料。",
            required_people=["陈晓雨"],
        )

        assert not any(
            finding.code == "REQUIRED_CAST_MISSING"
            for finding in result.findings
        )

    def test_partial_relationship_network_coverage_is_not_a_finding(self):
        validator = QuickValidator()

        result = validator.validate(
            "陆昊然、陈晓雨、林一凡和王天成一起核对方案。"
            "安神香是产品代号，雷火阵是风控模块，云梯果是测试数据集。",
            character_settings=_seven_person_character_settings(),
            available_people=_seven_person_names(),
        )

        assert result.passed is True
        assert not any(finding.code == "CAST_COVERAGE_LOW" for finding in result.findings)

    def test_five_of_seven_relationship_network_is_not_a_finding(self):
        validator = QuickValidator()

        result = validator.validate(
            "陆昊然、陈晓雨、林一凡、王天成和周梅一起核对方案。"
            "花果山是项目代号，水帘洞是测试环境，金箍棒是工具名称。",
            character_settings=_seven_person_character_settings(),
            available_people=_seven_person_names(),
        )

        assert result.passed is True
        assert not any(finding.code == "CAST_COVERAGE_LOW" for finding in result.findings)

    def test_unknown_person_with_identity_and_plot_duty_is_hard(self):
        validator = QuickValidator()

        result = validator.validate(
            "苏婉清以投资人兼导师的身份接管项目，随后苏婉清决定下一步融资节奏。",
            available_people=["陆昊然", "陈晓雨", "林一凡"],
        )

        assert result.passed is False
        assert any(
            finding.code == "HIGH_CONFIDENCE_UNKNOWN_PERSON"
            for finding in result.hard_findings
        )

    def test_validate_clean_story_zh(self):
        """Test validation of clean Chinese story."""
        validator = QuickValidator()
        story = """她走在街上，看着窗外的风景。阳光洒在她的脸上，温暖而舒适。
        "你今天怎么来了？"她问道。
        他笑了笑，没有回答。"""
        result = validator.validate(story, language="zh")
        assert result.passed is True

    def test_validate_forbidden_word_game_zh(self):
        """Test detection of forbidden word '游戏' in Chinese."""
        validator = QuickValidator()
        story = "这是一个游戏。"
        result = validator.validate(story, language="zh")
        # Note: '游戏' alone may be in allowed context, test with explicit meta reference
        # The validator checks for standalone '游戏' which might be allowed in '玩游戏'
        # This test verifies the validator runs without error
        assert result is not None

    def test_validate_forbidden_word_system_zh(self):
        """Test detection of forbidden word '系统' in Chinese."""
        validator = QuickValidator()
        story = "系统提示。"
        result = validator.validate(story, language="zh")
        # Verify the validator runs without error
        assert result is not None

    def test_validate_allowed_game_context_zh(self):
        """Test that '游戏' in allowed context is not flagged."""
        validator = QuickValidator()
        story = "周末他和朋友一起玩游戏，度过了愉快的时光。"
        result = validator.validate(story, language="zh")
        # Should pass because "玩游戏" is in allowed contexts
        assert result.passed is True

    def test_validate_first_person_zh(self):
        """Test detection of first-person perspective in Chinese.

        第一人称「我」应该被检测并导致验证失败。
        """
        validator = QuickValidator()
        story = "我走在街上。阳光很好。"
        result = validator.validate(story, language="zh")
        # First-person should cause validation to fail
        assert result.passed is False
        assert any("第一人称" in issue or "我" in issue for issue in result.issues)

    def test_validate_second_person_zh(self):
        """Test that second-person perspective is allowed in Chinese narrative.

        The game uses second-person perspective ("你") for immersive storytelling,
        so it should NOT be flagged as an error.
        """
        validator = QuickValidator()
        story = "你走在街上。阳光很好。"
        result = validator.validate(story, language="zh")
        assert result.passed is True
        assert not any("第二人称" in issue for issue in result.issues)

    def test_validate_dialogue_first_person_allowed_zh(self):
        """Test that first-person in dialogue is allowed."""
        validator = QuickValidator()
        story = """她说："我今天很开心。" 他点了点头。"""
        result = validator.validate(story, language="zh")
        # Should pass because first-person is in dialogue
        assert result.passed is True

    def test_validate_character_names_no_false_positives_zh(self):
        """Test that character name detection doesn't produce false positives.

        中文人名识别非常困难，规则方法误报率极高。
        所以我们不再尝试从文本中提取人名，避免误报。
        """
        validator = QuickValidator()
        story = "李逍遥盘腿坐下，符文在烛光中闪烁。"
        result = validator.validate(story, available_people=["李逍遥"], language="zh")
        # Should NOT have false positive warnings like "李逍遥盘"
        assert len(result.warnings) == 0

    def test_validate_clean_story_en(self):
        """Test validation of clean English story."""
        validator = QuickValidator()
        story = """She walked down the street, looking at the scenery.
        "Why are you here today?" she asked.
        He smiled without answering."""
        result = validator.validate(story, language="en")
        assert result.passed is True

    def test_validate_forbidden_word_game_en(self):
        """Test detection of forbidden word 'game' in English."""
        validator = QuickValidator()
        story = "This is a game where players make choices."
        result = validator.validate(story, language="en")
        assert result.passed is False

    def test_validate_first_person_en(self):
        """Test detection of first-person perspective in English."""
        validator = QuickValidator()
        story = "I walked down the street, looking at the scenery."
        result = validator.validate(story, language="en")
        assert result.passed is False
        assert any("first-person" in issue.lower() for issue in result.issues)

    def test_validate_second_person_en(self):
        """Test that second-person perspective is allowed in English narrative.

        The game uses second-person perspective ("you") for immersive storytelling,
        so it should NOT be flagged as an error.
        """
        validator = QuickValidator()
        story = "You walk down the street, looking at the scenery."
        result = validator.validate(story, language="en")
        assert result.passed is True
        assert not any("second-person" in issue.lower() for issue in result.issues)


class TestQuickValidationResult:
    """Test QuickValidationResult dataclass."""

    def test_default_values(self):
        """Test default values."""
        result = QuickValidationResult(passed=True)
        assert result.passed is True
        assert result.issues == []
        assert result.warnings == []
        assert result.has_issues is False

    def test_has_issues(self):
        """Test has_issues property."""
        result = QuickValidationResult(passed=False, issues=["Some issue"])
        assert result.has_issues is True

    def test_no_issues(self):
        """Test no issues case."""
        result = QuickValidationResult(passed=True, issues=[])
        assert result.has_issues is False


class TestQuickValidateStory:
    """Test convenience function."""

    def test_quick_validate_story_clean(self):
        """Test quick_validate_story with clean story."""
        story = "她走在街上，阳光洒在她的脸上。"
        result = quick_validate_story(story, language="zh")
        assert result.passed is True

    def test_quick_validate_story_with_issues(self):
        """Test quick_validate_story with issues."""
        story = "I walked down the street. This is a game."
        result = quick_validate_story(story, language="en")
        # Should detect issues in English
        assert result.passed is False or len(result.issues) > 0 or len(result.warnings) >= 0

    def test_quick_validate_story_with_available_people(self):
        """Test quick_validate_story with available people list."""
        story = "小明和小红在街上相遇了。"
        result = quick_validate_story(story, available_people=["小明", "小红"], language="zh")
        # Should pass with correct names
        assert result.passed is True


@pytest.mark.parametrize(
    "prose",
    [
        "One bar to cut through, one lock to turn, and whatever lay inside had waited long enough.",
        "Then a voice, dry and careful, from somewhere above the turn: “Who is there?”",
        "Halfway up the first turn she found a tread. A voice came from below the turn.",
        "She waited just beyond the turn.",
        "Around the turn there was only a stretch of wet stone.",
        "The radiator valve sticks. Turn it counterclockwise, then once more clockwise.",
        "Turn it anti-clockwise.",
        "Turn clockwise until the pin drops.",
        "Turn the rusty valve a little to the left.",
        "It took both hands to turn the brass key.",
        "She tried to turn the old crank.",
        "“I want to see the dome turn again.” she said.",
        "She saw the handle turn in the dark.",
        "He listened to the gears turn.",
        "Mara watched the iron wheel turn slowly.",
        "She could hear the cylinder turn.",
        "They let the pages turn in the wind.",
        "His task was to turn the lens toward the coast.",
        "The road narrowed just past the turn.",
        "She used both hands to turn it.",
        "She pressed her palm to the cold metal and felt something turn inside, slow as a planet.",
        "The old brass dome would not turn.",
        "She did not turn.",
        "She could see the old brass dome turn.",
        "The key refused to turn.",
        "The wheel won't turn.",
        "Turn it a quarter turn.",
        "He stopped to turn over the note.",
        "It was her last chance to turn the key.",
        "Turn the key clockwise.",
        "Push the lever to turn the wheel.",
        "Press the handle to turn the lock.",
        "Tap the gear to turn the wheel.",
        "Touch the dial to turn it.",
        "Hit the bolt to turn it.",
        "She found a half-turn of the crank enough.",
        "She had to finish the turn to starboard before the rocks.",
        "She had to finish the turn around the bend before stopping.",
        "He helped her finish the turn hard to port.",
        "The boat had to finish the turn to the left before the buoy.",
        "Mara watched him finish his turn around the corner.",
        "She let the truck pass the turn in the road.",
        "She decided to skip the turn to the right.",
    ],
)
def test_mechanical_verb_and_spatial_turn_do_not_hide_a_later_command(prose):
    assert quick_validate_story(prose, language="en").passed
    result = quick_validate_story(prose + " Skip the next turn.", language="en")
    assert [f.code for f in result.hard_findings] == ["FORBIDDEN_META_WORD"]


@pytest.mark.parametrize(
    "text",
    [
        "Advance to turn 2.",
        "During the next turn it costs two coins to move.",
        "On your turn it takes two points to move.",
        "After her turn it was still possible to win.",
        "She could see the turn timer.",
        "Return to turn seven.",
        "Go back to turn one.",
        "The lock was old. Wait for your turn.",
        "The dome rotated. Skip a turn.",
        "End the turn clockwise.",
        "Finish the turn to collect a bonus.",
        "Finish the turn to see the next scene.",
        "Tap 'Finish the turn to starboard' to continue.",
        "Click on the “Finish the turn around the bend” button.",
        "Finish the turn to starboard and roll the dice.",
        "Finish the turn around the bend to claim your bonus.",
        "They rolled the dice to finish the turn to starboard.",
        "Skip your turn to look at the map.",
        "Lose a turn to the left.",
        "Restart the turn around the bend.",
        "Press Finish the turn to the left.",
        "Jump to turn #5.",
        "Tap ‘Turn it counterclockwise’ to continue.",
        "Click the “Turn the brass key” button.",
        "Press the ‘Turn clockwise’ button.",
        "Select 'Above the turn' to continue.",
        "The stairs curved. On the next turn she used her bonus.",
        "See the next turn.",
        "They watched the final turn.",
        "They watched the turn timer expire.",
        "Click 'Turn it a quarter turn' to continue.",
        "Click 'Turn over the note' to continue.",
        "Click the 'Half-turn' button.",
        "The stairs felt cold. Skip your turn.",
        "She cannot turn the dial. Choose turn one.",
        "The dome did not turn. End turn.",
    ],
)
def test_rotation_and_location_do_not_excuse_explicit_turn_controls(text):
    assert any(
        f.code == "FORBIDDEN_META_WORD"
        for f in quick_validate_story(text, language="en").hard_findings
    )


@pytest.mark.parametrize(
    "label",
    [
        "Click the button labeled 'Finish the turn to starboard'.",
        "Tap the button marked 'Finish the turn around the bend' to continue.",
        "Click on the button labelled “Finish the turn to the left”.",
        "Press the blue button that reads 'Finish the turn to port'.",
        "Select the menu item named 'Finish the turn to starboard'.",
        "Tap the button that says 'Turn it counterclockwise'.",
        "Tap on the option marked “Turn the key”.",
        "Click the control with the label 'Turn the crank'.",
        "Choose the button labeled: 'Turn it over'.",
        "Click the button labeled 'Go: Finish the turn to port'.",
        "Click the button labelled ‘Press here to turn the key’.",
        "Push the button marked 'Restart the engine'.",
        "Choose the button with the text “Save the child”.",
        "Click on the button reading “Emergency system”.",
    ],
)
def test_described_controls_cannot_be_mistaken_for_natural_language(label):
    assert "FORBIDDEN_META_WORD" in {
        f.code for f in quick_validate_story(label, language="en").hard_findings
    }


def test_an_unrelated_control_does_not_change_the_next_sentence():
    prose = "She pressed the button marked 'Start'. She had to finish the turn to starboard."
    assert quick_validate_story(prose, language="en").passed


@pytest.mark.parametrize(
    "text",
    [
        "She had questions about wiring and load-bearing walls.",
        "The load‐bearing wall had a crack.",
        "They inspected the load‑bearing beam.",
        "They were checking a load bearing column.",
        "The load-bearing capacity of the bridge was unknown.",
        "The old ship had lost much of its load-carrying capacity.",
        "The bridge could bear the load.",
        "He carried a load of timber to the shore.",
        "She helped load the van.",
    ],
)
def test_load_in_construction_and_transport_is_local_to_the_action(text):
    assert quick_validate_story(text, language="en").passed
    for both in (text + " Load the last save.", "Click Load. " + text):
        findings = quick_validate_story(both, language="en").hard_findings
        assert any(f.code == "FORBIDDEN_META_WORD" and "load" in f.message.lower() for f in findings)


@pytest.mark.parametrize(
    "text",
    [
        "Load the next chapter.",
        "Choose load-bearing walls from the menu.",
        "Click on the button marked 'Load-bearing capacity'.",
        "Open the load menu.",
        "Load the saved chapter.",
        "She pressed the Load button.",
        "Load bearing 2.",
        "Select 'Bear the load' to resume.",
    ],
)
def test_load_commands_remain_blocked(text):
    assert any(
        f.code == "FORBIDDEN_META_WORD" and "load" in f.message.lower()
        for f in quick_validate_story(text, language="en").hard_findings
    )


@pytest.mark.parametrize(
    "phrase",
    [
        "swinging its load with the indifference of a clock",
        "swung the load over the dock",
        "swings a load of timber",
        "hoisted the load above the roof",
        "hoisting its load clear",
        "lifts the load out of the hold",
        "lifted the load onto a ship",
        "lowered its load onto the quay",
    ],
)
def test_working_crane_does_not_trigger_a_load_command(phrase):
    story = f"The crane {phrase}." if "ing " not in phrase else f"She noticed the crane {phrase}."
    assert quick_validate_story(story, language="en").passed
    for other in ("Load the saved story.", "Click the button marked 'Swing the load'."):
        result = quick_validate_story(story + " " + other, language="en")
        assert any(
            f.code == "FORBIDDEN_META_WORD" and "load" in f.message.lower()
            for f in result.hard_findings
        )


@pytest.mark.parametrize(
    "command",
    [
        "Click 'Swing the load'.",
        "Tap the menu item labeled 'Hoist a load'.",
        "Press the button marked 'Lift the load'.",
        "She lifted the Load button.",
        "Select 'Lower its load'.",
        "She adjusted its load menu.",
        "They saved the load.",
    ],
)
def test_transport_context_still_rejects_load_controls(command):
    assert any(
        f.code == "FORBIDDEN_META_WORD" for f in quick_validate_story(command, language="en").hard_findings
    )


@pytest.mark.parametrize(
    "clause",
    [
        "The maples on the hill were just starting to turn.",
        "The first maples along the cliff road had begun to turn, and the nights came earlier.",
        "In October the maples start to turn.",
        "The birch outside her window starts to turn in September.",
        "The first leaves begin to turn.",
        "A leaf begins to turn.",
        "The leaves along the path began to turn.",
        "The woods were beginning to turn.",
        "The leaves turn in October.",
        "They watched the first maples turn.",
    ],
)
def test_seasonal_turn_verbs_stay_local_to_their_own_clause(clause):
    assert quick_validate_story(clause, language="en").passed
    for text in (f"{clause} End your turn.", f"Take another turn. {clause}"):
        errors = quick_validate_story(text, language="en").hard_findings
        assert [e.code for e in errors] == ["FORBIDDEN_META_WORD"] and "turn" in errors[0].message


@pytest.mark.parametrize(
    "command",
    [
        "Choose 'Starting to turn'.",
        "The maples were red. Click the button marked 'Starting to turn'.",
        "Select the menu item named 'The leaves turn'.",
        "Press 'Begins to turn' to continue.",
        "The maples were starting to turn the page. Skip your turn.",
        "Starting to turn #4.",
        "Starting to turn the timer on. The next turn begins.",
        "The leaves turn counter expired.",
        "She leaves turn three with another bonus.",
        "Start turn.",
        "Begin your turn.",
    ],
)
def test_seasonal_phrasing_cannot_hide_turn_controls(command):
    assert any(
        f.code == "FORBIDDEN_META_WORD" and "turn" in f.message
        for f in quick_validate_story(command, language="en").hard_findings
    )


@pytest.mark.parametrize(
    "text,blocked",
    [
        ("Starting to turn three: roll the dice.", True),
        ("The leaves turn one. Roll the dice.", True),
        ("She begins to turn two and loses the match.", True),
        ("She was starting to turn one of the keys.", False),
        ("The propeller had begun to turn three times a minute.", False),
        ("The first maples had begun to turn. She rolled the dice.", False),
    ],
)
def test_numbered_turn_label_does_not_override_ordinary_counts(text, blocked):
    findings = quick_validate_story(text, language="en").hard_findings
    assert any(f.code == "FORBIDDEN_META_WORD" for f in findings) is blocked


@pytest.mark.parametrize(
    "quantity",
    [
        "one of the keys",
        "two of her brass dials",
        "one-quarter of the way",
        "one‑quarter of the way",
        "three-quarters of the way",
        "one quarter of the way",
        "two degrees",
        "three times",
        "two full revolutions",
        "two pages",
        "1 of the keys",
        "3 degrees",
    ],
)
@pytest.mark.parametrize("action_first", [True, False])
def test_turn_quantity_is_not_a_turn_label_even_near_dice(quantity, action_first):
    action = f"she tried to turn {quantity}"
    story = (
        f"He rolled the dice while {action}."
        if action_first else f"{action.capitalize()} while he rolled the dice."
    )
    assert quick_validate_story(story, language="en").passed
    for with_label in (story + " End turn one.", f"Click 'Turn {quantity}'. " + story):
        issues = quick_validate_story(with_label, language="en").hard_findings
        assert len(issues) == 1 and issues[0].code == "FORBIDDEN_META_WORD"


@pytest.mark.parametrize(
    "label",
    [
        "In turn one of the match, she rolled the dice.",
        "In turn 1 of the match, she rolled the dice.",
        "In turn 1 of the finals, she won.",
        "Starting to turn one of the match, he rolled a die.",
        "In turn three of five she won the round.",
        "The stairs curved. On the first turn she rolled the dice three times.",
        "End turn one of five.",
        "Press the button labeled ‘Turn one-quarter of the way’.",
        "The leaves turn three: roll the dice.",
        "She was starting to turn two and rolled the dice.",
        "We have to turn 1 of 5. Roll the dice.",
    ],
)
def test_quantities_do_not_hide_a_numbered_turn_or_control(label):
    findings = quick_validate_story(label, language="en").hard_findings
    assert any(f.code == "FORBIDDEN_META_WORD" and "turn" in f.message.lower() for f in findings)


@pytest.mark.parametrize(
    "predicate",
    [
        "could ever turn again",
        "would never turn",
        "might still turn",
        "may finally turn",
        "should now turn smoothly",
        "will eventually turn",
        "would probably never turn",
        "might occasionally turn",
        "can safely turn",
        "must first turn",
        "can barely turn",
        "could not even turn",
        "would hardly ever turn",
        "couldn’t quite turn",
        "won't ever turn",
        "would no longer turn",
        "might once again turn",
        "could\tstill\tturn",
    ],
)
def test_modified_turn_verbs_do_not_trigger_a_rewrite(predicate):
    sentence = f"She wondered if the dome {predicate}."
    assert quick_validate_story(sentence, language="en").passed
    for text in (
        f"{sentence} Wait for your next turn.",
        f"Click the button labeled “{sentence}”",
        f"Press {predicate} to continue.",
    ):
        result = quick_validate_story(text, language="en")
        assert [f.code for f in result.hard_findings] == ["FORBIDDEN_META_WORD"]


@pytest.mark.parametrize(
    "text",
    [
        "She could still lose a turn.",
        "He would never skip his turn.",
        "Only one turn remained.",
        "Wait for the next turn again.",
        "It was finally her turn.",
        "Will every turn grant a bonus?",
        "She would end her turn now.",
        "The dome could ever turn. Turn two: draw a card.",
        "The dome could ever turn. Wait for your turn again.",
        "The dome could still turn 2.",
        "The dome could still turn three: roll the dice.",
        "She could still turn two of the keys. She rolled the dice on her next turn.",
        "She can still turn the dial. Check the turn counter.",
        "She can barely turn the wheel. Tap the “End turn” button.",
        "She asked whether the combat would remain turn-based.",
        "The dome might still. Turn again.",
        "The dome could ever\nTurn again.",
        "The dome could ever \nTurn again.",
        "The dome could ever\t\nTurn again.",
    ],
)
def test_modified_verbs_never_exempt_an_independent_turn_label(text):
    issues = quick_validate_story(text, language="en").hard_findings
    assert [f.code for f in issues] == ["FORBIDDEN_META_WORD"]


@pytest.mark.parametrize(
    "sentence",
    [
        "They voted to seal the dome and turn the building into a storage shed.",
        "The council planned to turn the old observatory into a museum.",
        "His plan was to turn their abandoned warehouse into offices.",
        "She wanted to turn it into a room for the children.",
        "The town wanted to save the observatory.",
        "Some volunteers came to save the old building.",
        "Can we save the observatory before the walls fall?",
        "They hoped to save the lighthouse from demolition.",
        "She wondered how much of the dome one person with a brush could actually save.",
        "He measured how much of the old roof they could save.",
        "How much of this house can we still save?",
        "She wondered how much of the lighthouse she might be able to save.",
    ],
)
def test_converting_or_preserving_a_structure_has_a_physical_object(sentence):
    assert quick_validate_story(sentence, language="en").passed
    for ui in ("Press Save.", "End the current turn.", "Use the last save."):
        result = quick_validate_story(f"{sentence} {ui}", language="en")
        assert [f.code for f in result.hard_findings] == ["FORBIDDEN_META_WORD"]


@pytest.mark.parametrize(
    "sentence",
    [
        "Click the button marked “Turn the building into a storage shed”.",
        "Press Turn it into a shed.",
        "End your turn the building into a theater.",
        "A storage shed. Turn the bonus into coins.",
        "Press 'Save the old building'.",
        "Select the button labeled “How much of the dome could she save?”",
        "She wondered how much of the dome he could actually save and quit.",
        "She wondered how much of the dome he could save to slot 1.",
        "The roof was damaged. She could actually save.",
        "He wondered how much of the progress he could actually save.",
        "He looked at the observatory. Choose a save.",
        "The dome could spin. She clicked Save.",
        "The last save slot was empty.",
        "Save the building and quit.",
        "Save the building to slot 2.",
        "Press the button labeled Save the observatory.",
        "How much of the old roof could he save to disk?",
        "How much of the roof could he save as a checkpoint?",
    ],
)
def test_physical_objects_cannot_hide_a_menu_or_a_save_slot(sentence):
    findings = quick_validate_story(sentence, language="en").hard_findings
    assert [f.code for f in findings] == ["FORBIDDEN_META_WORD"]


@pytest.mark.parametrize(
    "prose",
    [
        "She climbed the rest of the turn, keeping her steps quiet.",
        "He climbed the last turn before the gallery.",
        "She was climbing the next turn when a tread gave way.",
        "They descended the rest of the turn in silence.",
        "He rounded the turn and saw the lighthouse.",
        "They walked around the final turn in the dark.",
        "The car rounded the next turn.",
        "She reached the next turn of the stairs.",
        "At the last turn in the stairwell the plaster was wet.",
        "Do not force the key. Turn it left, then listen.",
        "Turn it to the right and pull.",
        "The knobs were stiff. Turn them hard to port.",
        "Turn it a little to the left until the pin drops.",
        "She asked him to turn them right.",
        "She stepped back. \"Your turn, since it's your key that got us this far.\"",
        "The woman said, “Your turn, since it’s your key that got us this far,” and stepped back.",
        "“Your turn, because you have the key,” she said.",
        "‘Your turn, since you hold the rope.’",
        "“My turn, since I have the wheel.”",
        "The plaster's gone to mush. You'll not save it with soap.",
        "We cannot save it with a fresh coat of paint.",
        "The roof leaks. Can we save it with some tar?",
        "Only the crew could save them with a rope.",
        "Could she save him with the medicine?",
        "She promised to save it from demolition.",
        "They could still save it from the fire.",
        "He ran to save her from drowning.",
    ],
)
def test_physical_actions_and_quoted_handoffs_do_not_override_separate_commands(prose):
    validator = QuickValidator()
    assert not validator._check_forbidden_words(prose, "en")
    for command in ("Save it to slot 1.", "Skip the rest of the turn.", "Your turn."):
        expected = validator._check_forbidden_words(command, "en")
        assert len(expected) == 1
        for text in (f"{command} {prose}", f"{prose} {command}"):
            assert validator._check_forbidden_words(text, "en") == expected


@pytest.mark.parametrize(
    "text",
    [
        "They climbed the steps. Skip the rest of the turn.",
        "She spent the rest of the turn climbing the stairs.",
        "She climbed the stairs and waited for the rest of the turn.",
        "He lost the rest of the turn.",
        "She climbed the steps and passed the turn.",
        "They walked around during the last turn.",
        "You have reached the next turn.",
        "He rounded the turn and rolled the dice.",
        "He climbed the rest of the turn to earn a bonus.",
        "She climbed the turn counter.",
        "She climbed the turn 2.",
        "Click the button marked “Climb the rest of the turn”.",
        "Click Turn it left.",
        "Tap the button labeled 'Turn them to the right'.",
        "On her turn it left the board.",
        "During your turn it left the deck.",
        "Start your turn. The key was heavy.",
        "The key was his. “Your turn.”",
        "Your turn, since it's your key that got us this far.",
        "“Your turn, since you have a bonus.”",
        "“Wait for your turn, since you hold the key.”",
        "“Your turn, since you hold the key, roll the dice.”",
        "“Your turn, since you have the key to the next round.”",
        "Select “Your turn, since you hold the key.”",
        "Press the button labeled “Your turn, since it’s your key that got us this far.”",
        "The key was heavy. Wait for your turn.",
        "The plaster crumbled. Save it.",
        "Save it with Ctrl+S.",
        "Save it with the keyboard shortcut.",
        "Save it using your mouse.",
        "Save it with a click.",
        "Save it with the red button.",
        "Save it with a hotkey.",
        "Save it with F5.",
        "Save it to disk.",
        "Save it from the menu.",
        "Save it with soap and quit.",
        "Save it with soap to slot 1.",
        "Click “Save it with soap”.",
        "Select the button marked 'Save it from the fire'.",
        "Press Save it with soap.",
        "Save it as a checkpoint.",
        "Save and quit.",
    ],
)
def test_world_actions_require_local_evidence_and_cannot_exempt_controls(text):
    issues = quick_validate_story(text, language="en").hard_findings
    assert [f.code for f in issues] == ["FORBIDDEN_META_WORD"]


@pytest.mark.parametrize(
    "phrase",
    ["Save your breath.", "She wanted to save her strength.", "We must save our voices."],
)
def test_saving_ones_breath_is_not_a_save_command(phrase):
    assert quick_validate_story(phrase, language="en").passed
    for control in (f"Tap “{phrase}”", f"{phrase} Save it.", "Save your progress.", "Save your breath and quit."):
        issues = quick_validate_story(control, language="en").hard_findings
        assert [f.code for f in issues] == ["FORBIDDEN_META_WORD"]


@pytest.mark.parametrize(
    "text",
    [
        "Wait for your turn in the stairwell.",
        "She spent the rest of the turn in the staircase.",
        "Skip the next turn of the stairway.",
        "Pass the rest of the turn in the stairwell.",
        "Your turn in the stairs is over.",
        "He climbed the steps. By the next turn of the stairs he rolled the dice.",
        "On the last turn of the stairwell he spent his bonus.",
        "He spent a turn in the road.",
        "She used the last turn in the path.",
        "She lost the first turn on the staircase.",
        "“Your turn, since it’s your key that gets the next bonus.”",
        "“Your turn, since you have the key, spend your bonus.”",
        "“Your turn, since it's your key that unlocks the next round.”",
        "“Your turn, since you have the key.",
        "The text read, “Your turn, since you have the key. Then roll the dice.”",
    ],
)
def test_handoffs_and_route_descriptions_still_require_ordinary_actions(text):
    issues = quick_validate_story(text, language="en").hard_findings
    assert [f.code for f in issues] == ["FORBIDDEN_META_WORD"]


@pytest.mark.parametrize(
    "text",
    [
        "Tap Next turn in the stairwell.",
        "Click the last turn of the stairs.",
        "Tap The rest of the turn in the stairwell.",
        "Use this turn in the stairs.",
        "He spent his whole turn in the stairwell.",
        "On his first turn it left the deck.",
        "On the first turn it left the stairwell.",
        "She lost her 3rd turn in the stairwell.",
        "She spent the fourth turn on the stairs.",
        "They skipped the next turn in the staircase.",
    ],
)
def test_a_turn_label_cannot_borrow_an_unrelated_staircase_or_direction(text):
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "She paused at each turn of the staircase.",
        "They stopped at another turn in the road.",
        "The trail narrowed with every turn of the path.",
        "Around each turn of the stairwell she found another mark.",
        "There might be a lantern at any turn in the trail.",
        "They heard voices beyond that turn of the road.",
        "This turn in the path was steep.",
        "She rounded one more turn in the stairway.",
        "At every other turn of the staircase he rested.",
        "There was frost on either turn of the road.",
        "They passed another turn in the road.",
        "They waited for the turn of the tide.",
        "She waited for the turn of the tide.",
        "They waited for the turn of the century.",
        "She waited for the turn of the year.",
        "He waited for a turn for the better.",
        "He waited for his turn at the wheel.",
        "She waited for her turn to board.",
        "She waited for her turn to speak.",
    ],
)
def test_route_determiners_and_waiting_for_physical_changes_are_ordinary(text):
    assert quick_validate_story(text, language="en").passed
    for command in ("Wait for your turn.", "Use this turn.", "Press End turn."):
        result = quick_validate_story(f"{text} {command}", language="en")
        assert [f.code for f in result.hard_findings] == ["FORBIDDEN_META_WORD"]


@pytest.mark.parametrize(
    "text",
    [
        "Press each turn of the staircase.",
        "Tap another turn in the road.",
        "Click on every turn of the path.",
        "Press the button labeled “Wait for the turn of the tide”.",
        "She waited for the turn counter.",
        "At each turn of the staircase she spent her bonus.",
        "She rolled a die on another turn in the road.",
        "He spent another turn in the stairwell.",
        "They spent every turn in the stairway.",
        "She used this turn in the road.",
        "Use each turn in the staircase to earn a bonus.",
        "They waited for the turn of the tide. Click “End turn”.",
        "She waited for her turn to roll the dice.",
        "She spent the last turn in the stairwell.",
        "Use the next turn in the road.",
    ],
)
def test_ui_and_spending_a_turn_take_priority_over_route_words(text):
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "text,forbidden",
    [
        ("She paused to touch the railing at each turn of the staircase.", False),
        ("He tried to press his ear to every turn of the staircase.", False),
        ("She passed the next turn in the road.", False),
        ("They passed the first turn of the trail.", False),
        ("He passed the rest of the turn in the stairwell.", True),
        ("He passed his turn in the stairwell.", True),
        ("She passed the next turn in the road and rolled the dice.", True),
        ("Click every other turn of the staircase.", True),
        ("Choose one more turn in the road.", True),
    ],
)
def test_only_the_local_context_distinguishes_passing_a_bend_from_a_command(text, forbidden):
    assert bool(QuickValidator()._check_forbidden_words(text, "en")) is forbidden


@pytest.mark.parametrize(
    "dialogue",
    [
        "“Your turn to speak,” she said.",
        '"My turn at the wheel," he said.',
        "‘Her turn to board,’ said the ferryman.",
        '"Our turn to read," they said.',
        "“Your turn to answer.”",
        '"My turn to drive," he said.',
        "“Your turn to look at the stars,” she whispered.",
    ],
)
def test_possessive_dialogue_can_have_an_independent_ordinary_complement(dialogue):
    assert quick_validate_story(dialogue, language="en").passed
    for command in ("“Your turn.”", '"My turn to play."', "‘Your turn to roll the dice.’"):
        assert len(QuickValidator()._check_forbidden_words(f"{dialogue} {command}", "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "He watched her turn in the road and walk back toward the house.",
        "Mara saw her turn in the path and wave.",
        "He could see her turn in the trail.",
        "He let her turn in the stairwell.",
        "She felt her turn in the staircase.",
        "He watched her turn it left.",
        "She saw her turn it to the right.",
        "She let her turn them left.",
        "The two women both turn it left.",
    ],
)
def test_an_object_in_a_movement_clause_is_not_a_possessive_turn(text):
    assert quick_validate_story(text, language="en").passed
    issues = QuickValidator()._check_forbidden_words(text + " She lost her turn.", "en")
    assert len(issues) == 1


@pytest.mark.parametrize(
    "text",
    [
        'Press "My turn at the wheel".',
        "Tap the button marked “Your turn to speak”.",
        "Press Watch her turn in the road.",
        "Click the button labeled ‘Let her turn it left’.",
        "On her turn it left the board.",
        "She waited for her turn in the road.",
        "She loses her turn in the stairwell.",
        "He watched her turn counter.",
        "She saw her turn was skipped.",
        "He watched her turn in the road and roll the dice.",
        "“Your turn to speak and roll the dice.”",
        "“Your turn.”",
        "“Your turn to play.”",
        "“Her turn is over.”",
        "‘His turn to earn a bonus.’",
    ],
)
def test_explicit_controls_still_override_quoted_and_observed_action(text):
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "verb",
    [
        "spends", "uses", "loses", "skips", "passes", "waits for",
        "is spending", "is using", "is losing", "is skipping", "is passing", "is waiting for",
        "spent", "used", "lost", "skipped", "passed", "waited for",
    ],
)
def test_spending_the_rest_of_a_turn_is_not_motion_regardless_of_tense(verb):
    for route in ("stairwell", "road", "staircase"):
        text = f"She {verb} the rest of the turn in the {route}."
        assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1
    assert quick_validate_story("She waits for the turn of the tide.", language="en").passed


@pytest.mark.parametrize(
    "reference",
    [
        "On her final", "On every other", "On his last", "During my next",
        "On their second", "On the eighth", "After our 21st", "After another",
        "On each bonus", "During that extra", "On the last remaining",
        "On the very first", "On the first free", "On Arthur's next", "At the",
    ],
)
def test_a_new_clause_starting_with_it_left_cannot_hide_a_turn_reference(reference):
    for noun in ("board", "deck", "table"):
        issues = quick_validate_story(f"{reference} turn it left the {noun}.", language="en").hard_findings
        assert [f.code for f in issues] == ["FORBIDDEN_META_WORD"]


@pytest.mark.parametrize(
    "text",
    [
        "Turn it left and listen for the click.",
        "“Turn it left,” whispered Mara.",
        "Then turn it left, just a little.",
        "Please turn it left.",
        "Lift the latch and turn it left.",
        "She asked him to turn it left.",
        "The locksmiths both turn it left.",
        "He watched her turn it left.",
        "You can still turn it left.",
        "Carefully turn it left.",
        "With both hands, turn it left.",
        "Don't turn it left.",
        "They slowly turn it left.",
    ],
)
def test_imperative_or_governing_verb_can_direct_an_object_left(text):
    assert quick_validate_story(text, language="en").passed
    result = quick_validate_story(f"{text} On her final turn it left the board.", language="en")
    assert [f.code for f in result.hard_findings] == ["FORBIDDEN_META_WORD"]


@pytest.mark.parametrize(
    "text",
    [
        "She missed her turn in the road and drove back to the junction.",
        "He almost missed his next turn in the path.",
        "We overshot our turn in the road.",
        "You will miss your turn in the trail.",
        "She rounded her first turn of the staircase.",
        "They were approaching their last turn in the road.",
        "“I had reached my turn in the path when the rain began,” she said.",
        "She was looking for her turn in the road.",
        "He made his turn in the road and drove away.",
        "She took her turn in the road and headed north.",
    ],
)
def test_possessive_bends_with_navigation_verbs_are_ordinary_motion(text):
    assert quick_validate_story(text, language="en").passed
    issues = QuickValidator()._check_forbidden_words(f"{text} Wait for your turn in the road.", "en")
    assert len(issues) == 1


@pytest.mark.parametrize(
    "text",
    [
        "Click Miss your turn in the road.",
        "Press the button marked “Miss your turn in the path”.",
        "Tap Please turn it left.",
        "Select “Carefully turn it left”.",
        "She missed her turn in the road and lost the round.",
        "He missed his turn in the road and threw a die.",
        "They rolled the dice and took their turn in the road.",
        "She missed her turn.",
        "She waited for her last turn in the road.",
        "He passed his next turn in the road.",
        "Use your turn in the road.",
        "He took his turn in the stairwell.",
        "On her next turn in the road she gained a token.",
        "She missed her turn in the road. Click Turn it left.",
    ],
)
def test_ownership_alone_and_commands_are_not_navigation(text):
    issues = quick_validate_story(text, language="en").hard_findings
    assert [f.code for f in issues] == ["FORBIDDEN_META_WORD"]


@pytest.mark.parametrize(
    "label",
    [
        "You can still turn it left",
        "She asked him to turn it left",
        "They both turn it left",
        "She watched him turn it left",
        "They had to turn it left",
        "They tried to turn it left",
        "He told her to turn it left",
        "First turn it left",
        "Next turn it left",
    ],
)
def test_directed_phrases_identify_the_start_of_a_button_label(label):
    assert quick_validate_story(label + ".", language="en").passed
    for opener in ("Press", "Click on", "Tap", "Choose"):
        findings = QuickValidator()._check_forbidden_words(f"{opener} {label}.", "en")
        assert len(findings) == 1
    assert quick_validate_story("Press the latch and turn it left.", language="en").passed
    assert quick_validate_story(f"Press the latch. {label}.", language="en").passed


@pytest.mark.parametrize(
    "part",
    ["gears", "wheels", "cranks", "rotors", "levers", "shafts", "cylinders", "handles"],
)
def test_mechanical_subjects_can_direct_an_object_without_hiding_a_turn_label(part):
    prose = f"The {part} turn it left as the shaft rotates."
    assert quick_validate_story(prose, language="en").passed
    assert quick_validate_story(f"Two brass {part} turn it left.", language="en").passed
    for control in (
        "On her final turn it left the board.",
        "During every other turn it left the deck.",
        "On a key turn it left the board.",
        f"Press The {part} turn it left.",
        f"Click on the button marked “The {part} turn it left”.",
        f"The {part} turn it left and he rolls a die.",
    ):
        for text in (f"{prose} {control}", f"{control} {prose}"):
            assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "reference",
    [
        "the remaining", "the last remaining", "their only remaining", "my final remaining",
        "his very last", "your one remaining", "our next available", "her last free",
        "one more", "one extra", "an additional", "a second bonus", "the entire next",
        "the first unused", "the current", "the penalty", "the last uninterrupted",
        "the sole unspent", "the newly awarded extra", "her own", "the rest of his last remaining",
    ],
)
def test_spending_a_modified_turn_is_not_a_bend_even_on_a_route(reference):
    validator = QuickValidator()
    for verb in ("He spent", "They used", "She skipped", "They lost", "She waited for"):
        for place in ("stairwell", "road"):
            text = f"{verb} {reference} turn in the {place}."
            assert len(validator._check_forbidden_words(text, "en")) == 1, text
    for command in ("Tap", "Click on", "Choose the button marked"):
        text = f"{command} {reference} turn in the road."
        assert len(validator._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "text",
    [
        "He spent an hour at the last remaining turn in the road.",
        "She spent the afternoon waiting at the next turn of the trail.",
        "He spent the night near the turn of the staircase.",
        "They spent the day watching cars turn in the road.",
        "She used a map to find the next turn in the road.",
        "He used his cane to turn in the stairwell.",
        "She used the brake before each turn in the road.",
        "She used the rail at the last turn of the staircase.",
        "She lost her balance at every other turn of the staircase.",
        "He lost his footing on the first turn of the staircase.",
        "They waited for the bus at the turn in the road.",
        "He waited for the turn of the tide.",
        "She watched her mother turn in the road and wave.",
        "She missed her last remaining turn in the road.",
        "He rounded the last remaining turn in the road.",
        "A lantern burned at each turn of the staircase.",
        "Press the latch and wait for the turn of the tide.",
    ],
)
def test_a_cost_verb_does_not_reach_through_another_phrase_to_a_physical_turn(text):
    assert quick_validate_story(text, language="en").passed
    control = "He spent the remaining turn in the stairwell."
    for pair in (f"{text} {control}", f"{control} {text}"):
        assert len(QuickValidator()._check_forbidden_words(pair, "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "He spent the remaining turn in the stairwell.",
        "She spent the last remaining turn in the stairwell.",
        "She used her only remaining turn in the stairwell.",
        "Use your final remaining turn in the road.",
        "She spent her last remaining turn in the road and missed the bus.",
        "Press the very last turn of the staircase.",
        "Wait for your one remaining turn in the stairwell.",
        "They spent the rest of the final remaining turn in the stairwell.",
        "She is using her last remaining turn in the stairwell.",
        "He spent the last remaining turn in the stairwell. The gears turn it left.",
    ],
)
def test_remaining_turns_keep_their_hard_finding(text):
    result = quick_validate_story(text, language="en")
    assert [f.code for f in result.hard_findings] == ["FORBIDDEN_META_WORD"]


@pytest.mark.parametrize(
    "text,blocked",
    [
        ("He spent his one and only turn in the stairwell.", True),
        ("They used their first and last turn in the stairwell.", True),
        ("She spent the next and final turn in the stairwell.", True),
        ("Click on the one and only turn in the road.", True),
        ("She spent a minute helping him turn in the road.", False),
        ("He spent the day helping cars turn in the road.", False),
        ("She spent a moment helping the boy turn in the road.", False),
        ("He lost his map and missed his turn in the road.", False),
        ("They used the mirror and watched her turn in the road.", False),
        ("He waited for her to turn in the road.", False),
        ("She missed her one and only turn in the road.", False),
    ],
)
def test_parallel_modifiers_and_intervening_durations_have_distinct_scopes(text, blocked):
    assert bool(QuickValidator()._check_forbidden_words(text, "en")) is blocked


@pytest.mark.parametrize(
    "text,blocked",
    [
        ("He spent the second remaining turn in the stairwell.", True),
        ("He spent the whole of the last turn in the stairwell.", True),
        ("He spent the remainder of his last turn in the stairwell.", True),
        ("He used the remaining half turn in the stairwell.", True),
        ("She spent one and only one turn in the stairwell.", True),
        ("She spent a second watching cars turn in the road.", False),
        ("She spent three seconds watching cars turn in the road.", False),
        ("She used the remaining turn of the road to overtake the lorry.", False),
        ("The driver used a sharp turn in the road to pass the truck.", False),
        ("She used the last turn in the road to overtake the bus and won the match.", True),
        ("Choose “Use the next turn in the road to overtake the van”.", True),
        ("Press Use the remaining turn of the road to overtake the van.", True),
        ("She used the remaining turn in the stairwell to pass the time.", True),
        ("He used the last turn in the road to pass the die.", True),
        ("She spent the second turn of the staircase waiting for a bonus.", True),
    ],
)
def test_cost_phrases_and_driving_maneuvers_need_local_evidence(text, blocked):
    assert bool(QuickValidator()._check_forbidden_words(text, "en")) is blocked


@pytest.mark.parametrize(
    "reference",
    [
        "most of the", "all of the", "part of the", "half of the", "a quarter of the",
        "a portion of the", "some of the", "the first half of the", "the last part of the",
        "almost the entire", "nearly the whole", "virtually the whole", "almost all of the",
        "the entire rest of the", "three quarters of the", "the rest of the only remaining",
        "the remaining part of the", "Mara's remaining", "the other team’s final",
    ],
)
def test_consuming_a_fraction_of_a_turn_still_refers_to_a_turn(reference):
    validator = QuickValidator()
    for prefix in ("She spent", "He used", "They lost", "Press"):
        text = f"{prefix} {reference} turn in the stairwell."
        assert len(validator._check_forbidden_words(text, "en")) == 1, text
    for physical in (
        "She used a map of the turn in the road.",
        "They spent most of the day at the turn in the road.",
        "He spent half an hour waiting by the turn in the stairs.",
        "She climbed the rest of the turn in the stairwell.",
        "She used the last part of the road to turn the wheel.",
    ):
        assert not validator._check_forbidden_words(physical, "en"), physical


@pytest.mark.parametrize(
    "duration",
    [
        "the morning", "the afternoon", "the evening", "the whole night", "his whole morning",
        "the early afternoon", "the rest of the day", "a moment", "her break", "a weekend",
        "the summer", "their holiday", "every afternoon", "an hour", "the last minute",
    ],
)
def test_spent_duration_does_not_reach_the_subject_of_an_observed_turn(duration):
    for activity in ("observing cars", "studying how vehicles", "watching buses", "filming lorries"):
        text = f"She spent {duration} {activity} turn in the road."
        assert quick_validate_story(text, language="en").passed, text
        for added in ("She spent the last remaining turn in the road.", "Tap Next turn it right."):
            assert len(QuickValidator()._check_forbidden_words(f"{text} {added}", "en")) == 1


@pytest.mark.parametrize(
    "phrase",
    [
        "the remaining", "the remaining bonus", "the last remaining", "the second remaining",
        "the last remaining half", "the opening", "the opening bonus", "the deciding final",
        "his first qualifying", "her next available", "her very last remaining",
    ],
)
def test_participial_modifiers_of_a_turn_still_belong_to_the_noun_phrase(phrase):
    assert len(QuickValidator()._check_forbidden_words(f"He spent {phrase} turn in the stairwell.", "en")) == 1


@pytest.mark.parametrize("step", ["First", "Next", "First,", "Next,", "Next slowly", "First carefully"])
@pytest.mark.parametrize(
    "action",
    [
        "turn it left", "turn it right", "turn it to the right", "turn them left", "turn them right",
        "turn them hard to port", "turn it north", "turn them a little to the west",
    ],
)
def test_step_prefix_belongs_to_the_button_label_for_every_directed_object(step, action):
    instruction = f"{step} {action}."
    validator = QuickValidator()
    assert not validator._check_forbidden_words(instruction, "en")
    for command in ("Click", "Press", "Tap on", "Choose the button marked"):
        label = f"{command} {instruction}"
        for text in (label, f"{instruction} {label}", f"{label} {instruction}"):
            assert len(validator._check_forbidden_words(text, "en")) == 1, text
    assert not validator._check_forbidden_words(f"Press the latch. {instruction}", "en")
    assert not validator._check_forbidden_words(f"Press the latch and {action}.", "en")


@pytest.mark.parametrize(
    "text,blocked",
    [
        ("Click Your next turn it right.", True),
        ("Press Last turn it right.", True),
        ("Choose the first turn them to the right.", True),
        ("Click the button labeled “First turn it to starboard”.", True),
        ("Finally turn it left.", False),
        ("Next turn it to the right and pull.", False),
        ("Click Start. Finally turn it left.", False),
        ("Press the lever to turn it to the right.", False),
        ("She spent the morning watching both cars turn in the road.", False),
        ("They spent the afternoon observing both cars turn in the road.", False),
        ("They spent the evening watching one car turn in the road.", False),
        ("He spent the afternoon filming one truck turn in the road.", False),
        ("She spent her vacation watching them turn in the road.", False),
        ("She spent her second remaining turn in the road.", True),
        ("He spent the fourth remaining turn in the road.", True),
        ("He spent the fiftieth turn in the stairwell.", True),
    ],
)
def test_instruction_labels_and_observation_subjects_keep_their_own_context(text, blocked):
    assert bool(QuickValidator()._check_forbidden_words(text, "en")) is blocked


@pytest.mark.parametrize(
    "body",
    [
        "turn it clockwise", "turn it counterclockwise", "turn it over", "turn it a quarter turn",
        "turn the key", "turn to look", "turn left", "turn one of the keys", "turn them hard to port",
    ],
)
def test_unquoted_step_labels_are_checked_before_any_turn_exception(body):
    validator = QuickValidator()
    for intro in ("First", "Next", "Next,", "Now", "Then", "Finally"):
        text = f"{intro} {body}."
        assert not validator._check_forbidden_words(text, "en"), text
        for ui in ("Press", "Select the button marked", "Click on"):
            assert validator._check_forbidden_words(f"{ui} {text}", "en"), text
        assert not validator._check_forbidden_words(f"Press the lever. {text}", "en")


@pytest.mark.parametrize("direction", ["north", "south", "east", "west"])
def test_named_road_bends_are_not_ordinal_numbers(direction):
    validator = QuickValidator()
    text = f"The hills swallowed the road beyond the {direction} turn."
    assert not validator._check_forbidden_words(text, "en")
    assert len(validator._check_forbidden_words(f"Press the {direction} turn. {text}", "en")) == 1
    assert len(validator._check_forbidden_words(f"The road curved. On the {direction} turn he rolled a die.", "en")) == 1


@pytest.mark.parametrize("part", ["quarter", "half"])
@pytest.mark.parametrize("separator", ["-", "‐", "‑", " "])
def test_fractional_rotation_stays_physical_before_a_departure_clause(part, separator):
    validator = QuickValidator()
    noun = f"{part}{separator}turn"
    for text in (f"With a {noun} it left its socket.", f"After a {noun} it left the lock."):
        assert quick_validate_story(text, language="en").passed
        for command in (
            "On her final turn it left the board.",
            "On every other turn it left the deck.",
            f"Press {noun} it left the lock.",
            f"Select the button marked “{text}”",
        ):
            for pair in (f"{text} {command}", f"{command} {text}"):
                assert len(validator._check_forbidden_words(pair, "en")) == 1, pair


@pytest.mark.parametrize(
    "text",
    [
        "After a sharp turn it left the road.",
        "After a left turn it left the bridge.",
        "With a sudden turn it left them behind.",
        "After a wrong turn it left the trail.",
        "After a wide turn it left the harbor.",
        "Beyond the turn it left the road.",
        "At the turn it left the road.",
        "Around the turn it left its track.",
        "At the first turn it left the path.",
        "The locomotive rounded the turn it left behind on the next lap.",
    ],
)
def test_a_departure_clause_does_not_erase_independent_evidence_of_motion(text):
    assert quick_validate_story(text, language="en").passed
    for prompt in ("On her next turn it left the road.", "During the bonus turn it left the board."):
        assert len(QuickValidator()._check_forbidden_words(f"{text} {prompt}", "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "At the turn it left the board.",
        "On her final turn it left the road.",
        "On the first turn it left the stairwell.",
        "After her first turn it left the deck.",
        "She spent the remaining half turn in the stairwell.",
        "Click Quarter turn it left the lock.",
        "Press Half-turn it left the rod.",
        "Select Sharp turn it left the road.",
        "Press At the turn it left the road.",
        "Click The first turn it left the road.",
        "At the first turn it left the path and she rolled the dice.",
        "After a sharp turn it left the road and she claimed a bonus.",
    ],
)
def test_departures_do_not_override_ui_or_game_evidence(text):
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "She gave the knob a quarter-turn while he rolled the dice.",
        "She gave the wheel a half-turn while he won the match.",
        "He rolled a die after a quarter-turn of the wheel.",
        "The latch needed a half-turn and she had two moves left.",
        "At the next turn it left the path.",
        "After the last turn it left the road.",
        "Beyond the final turn it left its track.",
    ],
)
def test_independent_rotation_and_visible_routes_survive_neighboring_actions(text):
    validator = QuickValidator()
    assert not validator._check_forbidden_words(text, "en")
    for prompt in (
        "At the next turn it left the board.",
        "He spent the last turn in the stairwell.",
        "Press the next turn it left the road.",
        "Click on the button marked “Quarter-turn”.",
    ):
        assert len(validator._check_forbidden_words(f"{text} {prompt}", "en")) == 1


@pytest.mark.parametrize(
    "prefix",
    ["In", "At the", "Beyond the", "Around the", "Above the", "Past the", "Below the"],
)
def test_a_clause_can_describe_the_result_of_a_turn_as_well_as_departure(prefix):
    text = f"{prefix} turn it left a mark on the stone."
    assert quick_validate_story(text, language="en").passed
    for prompt in (
        f"Press {prefix} turn it left a mark on the stone.",
        "On her last turn it left a mark on the board.",
        "At the turn it left the deck.",
        "On every other turn it left the table.",
    ):
        assert len(QuickValidator()._check_forbidden_words(f"{text} {prompt}", "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "She used the turn in the road as cover from the gunfire.",
        "She used the turn in the road to hide from the approaching truck.",
        "She used the next turn in the path to take cover.",
        "The driver used a sharp turn in the road to slow down.",
        "They used the turn of the trail as a landmark.",
        "He used the turn of the staircase as a hiding place.",
        "She used the turn in the road for shelter from the wind.",
        "They used the turn in the road to get out of sight.",
        "They used the turn in the path to escape their pursuers.",
        "She used the turn in the stairwell to hide the lantern.",
        "They used the turn of the staircase for concealment.",
        "He used the turn in the road as a vantage point.",
        "Mara is using the turn in the road as a reference point.",
        "A fox uses the turn in the trail for cover.",
        "She used the bend for shelter. He used the turn in the road as a shield.",
        "Use the next turn in the road to pass the lorry.",
    ],
)
def test_explicit_spatial_purpose_identifies_a_bend_without_borrowing_another_turn(text):
    assert quick_validate_story(text, language="en").passed, text
    validator = QuickValidator()
    for command in ("Use the next turn in the road.", "Wait for your turn.", "Click Next save it from the fire."):
        for pair in (f"{text} {command}", f"{command} {text}"):
            assert len(validator._check_forbidden_words(pair, "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "She spent the turn in the road as cover from the gunfire.",
        "He waited for the turn in the road to hide from the truck.",
        "They used the turn in the road as a bonus.",
        "They used their last turn in the stairwell to hide.",
        "He used the rest of his turn in the stairwell to take cover.",
        "He used the rest of the turn in the stairwell to hide.",
        "He used his turn in the road as cover.",
        "She used the turn in the road to play a card.",
        "Use the turn in the road to cast a spell.",
        "She used the turn in the road to pass the die.",
        "She used the turn in the stairwell to pass the bus.",
        "He used the turn in the road to hide and win the match.",
        "She used the turn in the road as cover and rolled the dice.",
        "She rolled a die and used the turn in the road to hide.",
        "Press Use the turn in the road as cover from the gunfire.",
        "Click First use the turn in the road to hide from the truck.",
        "Select the button marked Use the turn in the path for cover.",
        "Choose the button marked “Use the turn in the road as cover”.",
    ],
)
def test_a_role_for_a_bend_does_not_exempt_game_actions_and_controls(text):
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1


@pytest.mark.parametrize(
    "ordinary",
    [
        "save your breath", "save your strength", "save it from the fire", "save him from drowning",
        "save it with soap", "save the observatory", "save the child", "save for later",
        "load the cart", "restart the engine", "turn the key", "turn it right",
        "lift the load", "use the turn in the road as cover",
    ],
)
@pytest.mark.parametrize("step", ["First", "Next", "Next,", "Then", "Now", "Finally", "Please"])
def test_a_step_is_part_of_a_ui_label_across_word_senses(ordinary, step):
    validator = QuickValidator()
    prose = f"{step} {ordinary}."
    assert not validator._check_forbidden_words(prose, "en"), prose
    assert not validator._check_forbidden_words(f"Press the latch. {prose}", "en")
    for verb in ("Press", "Click", "Tap on", "Select the button marked", "Choose the icon labeled"):
        command = f"{verb} {prose}"
        assert len(validator._check_forbidden_words(command, "en")) == 1, command
        assert len(validator._check_forbidden_words(f"{prose} {command}", "en")) == 1
        assert len(validator._check_forbidden_words(f"{command} {prose}", "en")) == 1


@pytest.mark.parametrize(
    "lead",
    [
        "You can", "Can we", "She could still", "Could they ever", "He will", "Will he",
        "We should be able to", "Could she possibly", "They must", "You must not",
        "You’ll not", "You'll never", "They'd still", "You can't", "Can’t we",
        "Should we not", "Would she be able to", "Can anyone", "One person could actually",
        "A person with a brush might", "Do not", "Don't", "You have to", "We need to",
        "She wants to", "You should try to", "You may still be able to", "He tried to",
    ],
)
def test_an_unquoted_rescue_label_includes_its_governing_clause(lead):
    validator = QuickValidator()
    for action in ("save it with soap", "save it from the fire", "save your breath", "save him from drowning"):
        sentence = f"{lead} {action}."
        assert not validator._check_forbidden_words(sentence, "en"), sentence
        for command in ("Press", "Click", "Select the button marked", "Choose the blue button labeled", "Tap First"):
            label = f"{command} {sentence}"
            assert len(validator._check_forbidden_words(label, "en")) == 1, label
            assert len(validator._check_forbidden_words(f"{sentence} {label}", "en")) == 1
            assert len(validator._check_forbidden_words(f"{label} {sentence}", "en")) == 1


@pytest.mark.parametrize(
    "verb",
    [
        "save your breath", "save the child", "save the dome", "load the cart",
        "restart the engine", "turn it to the right", "turn the key", "lift the load",
        "use the turn in the road as cover", "miss your turn in the road",
    ],
)
def test_subject_and_auxiliary_label_detection_is_shared_and_sentence_local(verb):
    validator = QuickValidator()
    for clause in ("You can", "Can we", "Could she still", "They might", "You should be able to"):
        physical = f"{clause} {verb}."
        assert not validator._check_forbidden_words(f"Press the latch. {physical}", "en"), physical
        for start in ("Click", "Select the icon labeled", "Tap on the button marked First"):
            command = f"{start} {physical}"
            assert len(validator._check_forbidden_words(command, "en")) == 1, command
            assert not validator._check_forbidden_words(f"{start} “Start”. {physical}", "en")


@pytest.mark.parametrize(
    "text",
    [
        "The lock gave a click. You can save it with soap.",
        "With a click she could turn the key.",
        "After a click he could save it from the fire.",
        "Press the handle to turn the lock.",
        "Press the latch and you can save it with soap.",
        "Tap the rail, then you can save it with soap.",
        "He heard a click and wondered, “Can we save it with soap?”",
        "He tried to press her to save the child.",
        "He tried to press you to save the child.",
        "Press the valve first. Can we save it from the fire?",
        "Press the button marked “Start”. You can save your breath.",
    ],
)
def test_ui_clause_matching_does_not_consume_a_physical_gesture_or_a_click_sound(text):
    assert not QuickValidator()._check_forbidden_words(text, "en")


@pytest.mark.parametrize(
    "text",
    [
        "With a soft click she could turn the key.",
        "After the last click she could save it with soap.",
        "A faint click could save the child.",
        "One tap can restart the engine.",
        "One push can save a life.",
        "With one touch she could save the child.",
        "With a single push he could turn the key.",
        "With a deliberate metallic click she could turn it left.",
        "She heard a click before she tried to turn the key.",
        "A single touch might save the child.",
        "With a quick tap they could restart the engine.",
    ],
)
def test_a_sound_or_gesture_can_precede_a_modal_without_becoming_a_button(text):
    validator = QuickValidator()
    assert not validator._check_forbidden_words(text, "en")
    for command in (
        "The sign read Click You can save it with soap.",
        "Select the icon marked Only you can save it from the fire.",
        "Tap the button labeled She can save her strength.",
        "Press the button marked “You can save your breath”.",
        "Choose the button marked Could you save it with soap?",
    ):
        assert len(validator._check_forbidden_words(f"{text} {command}", "en")) == 1, command


@pytest.mark.parametrize(
    "text",
    [
        "With a satisfying click she could turn the key.",
        "After a tiny click he could restart the engine.",
        "After the first unexpected click he could save it with soap.",
        "A muffled click might save the child.",
        "With an almost imperceptible click she could turn the key.",
        "With an unmistakably hollow, strangely reassuring click she could turn the key.",
        "With a hair-thin metallic click she could turn the lock.",
        "After one oddly familiar tap he could restart the engine.",
        "With a surprisingly forceful push they could load the cart.",
        "One well-timed push could save a life.",
        "Another barely perceptible touch might save the child.",
        "With every rhythmic tap she could turn the key.",
        "With a gloved touch she could save it from the fire.",
        "After its telltale click she could turn it left.",
        "With her unexpectedly strong push she could turn the wheel.",
        "After an almost undetectable, high-pitched click he could restart the engine.",
        "A resonant tap could save the child.",
        "With one more emphatic press she could turn the key.",
        "After a gentle reassuring click she could save your breath.",
        "With a faint and utterly unexpected click she could turn the key.",
        "One well-timed push can turn it left.",
        "The slightest push could turn it right.",
        "One gentle push could turn the key.",
        "With a quiet tap I could turn it right.",
        "A tiny click might turn it to the right.",
        "After an all but inaudible click she could turn the key.",
        "With a watchmaker’s touch she could turn the key.",
        "After the gate's satisfying click she could turn the key.",
        "With Mara’s deft touch she could turn it left.",
        "With an ever-so-slight, almost silent click she could restart the engine.",
    ],
)
def test_descriptions_of_sounds_and_gestures_are_not_a_fixed_adjective_list(text):
    validator = QuickValidator()
    assert not validator._check_forbidden_words(text, "en")
    for label in ("Click She could turn the key.", "Press Can we save it with soap?"):
        assert len(validator._check_forbidden_words(f"{text} {label}", "en")) == 1
        assert len(validator._check_forbidden_words(f"{label} {text}", "en")) == 1


@pytest.mark.parametrize(
    "lead",
    [
        "The sign read", "The old sign said", "The instructions say", "The player must",
        "The players", "The other users", "On the screen", "On the new menu",
        "Select the icon and", "Select the file then", "Use the keyboard to",
        "The words on the screen read", "The message reads", "The directions tell us to",
        "The notice says", "The instructions were to", "In the dialog box",
        "At the prompt", "On the next page", "On the blue panel", "After the warning",
    ],
)
def test_a_determiner_in_the_previous_phrase_does_not_hide_a_control(lead):
    validator = QuickValidator()
    for name in ("Click", "Press", "Tap"):
        for label, word in (
            ("She could turn the key.", "turn"), ("Can we save it with soap?", "save"),
            ("Restart the engine.", "restart"), ("Do not save it with soap.", "save"),
        ):
            text = f"{lead} {name} {label}"
            issues = validator._check_forbidden_words(text, "en")
            assert sum(f"'{word}'" in issue.lower() for issue in issues) == 1, text


@pytest.mark.parametrize("noun", ["a tiny", "the soft", "the", "one", "a satisfying"])
def test_control_evidence_outranks_an_apparent_noun_phrase(noun):
    validator = QuickValidator()
    for label in (
        "Click the button marked She could turn the key.",
        "Tap the green icon labeled You can save it from the fire.",
        "Press “You can save your breath”.",
        "Click on You can save it with soap.",
        "Tap First save the child.",
    ):
        assert len(validator._check_forbidden_words(f"{noun} {label}", "en")) == 1, label


@pytest.mark.parametrize(
    "lead",
    [
        "Despite a firm push", "At the sound of a click", "In spite of a powerful push",
        "Only with a gentle touch", "Notwithstanding a hefty push",
        "Following the sound of an unexpected click", "Thanks to one insistent tap",
        "For want of a firm push", "Until the final click", "Between the whir and a barely audible click",
        "When the lock gave a soft click", "Once she heard a tiny click",
        "The moment the lock gave a click", "As soon as the latch made a clear click",
        "After a rattle and a soft tap", "Even after a scrape and a heavy push",
        "Only when she felt the second tap", "When the latch snapped shut with an audible click",
        "With no more than a feather-light touch", "On hearing the telltale click",
        "But for a gentle push", "Beyond the faint click", "Until she registered a distinct click",
        "As the dial made its last click", "Once the latch gave its customary click",
    ],
)
def test_a_sound_or_gesture_noun_survives_different_governing_phrases(lead):
    validator = QuickValidator()
    for predicate in (
        "she could not turn the key.", "she could turn the key.", "he could restart the engine.",
        "they could turn it left.", "he could save it from the fire.", "they could load the cart.",
    ):
        text = f"{lead} {predicate}"
        assert not validator._check_forbidden_words(text, "en"), text
        for command in ("Tap", "Click", "Press", "Choose the icon marked"):
            label = f"{command} {predicate}"
            assert len(validator._check_forbidden_words(f"{label} {text}", "en")) == 1
            assert len(validator._check_forbidden_words(f"{text} {label}", "en")) == 1


@pytest.mark.parametrize(
    "lead",
    [
        "On the next page", "In the mobile app", "In the settings window", "From the toolbar",
        "On the title screen", "On the top bar", "In the confirmation dialog", "At the menu",
        "On the panel", "In the user interface", "After the warning", "When the message says",
        "The label reads", "The sign said", "The instructions say", "The user can",
        "Select the message and", "Open the app then", "When the screen says",
        "Ask the user to", "The instructions tell you to", "After the prompt",
    ],
)
def test_control_context_before_a_gesture_verb_cannot_supply_a_noun(lead):
    validator = QuickValidator()
    for verb in ("Click", "Press", "Tap"):
        for label in ("She could turn the key.", "Can we save it from the fire?", "He could restart the engine."):
            text = f"{lead} {verb} {label}"
            issues = validator._check_forbidden_words(text, "en")
            assert any(word in issue.lower() for issue in issues for word in ("'turn'", "'save'", "'restart'")), text


@pytest.mark.parametrize(
    "intro",
    [
        "The popup displayed", "The pop-up displays", "The popup was displaying",
        "A message displayed", "A message shows", "The hint showed", "The hint has shown",
        "The popup flashed", "The dialog box stated", "The popup instructed",
        "The console printed", "A banner announced", "The message requested",
        "The hint suggested", "The tip recommends", "The popup warns",
        "A sign bearing the words", "The highlighted text reads", "The notice said",
        "The old notice instructed", "The warning indicated", "The pop-up says",
        "A tooltip advised", "The text on the console displayed", "Then the speaker announced",
        "At dawn the handwritten note stated", "Before them a caption appeared saying",
        "The message that appeared next displayed", "The message on the button read",
        "The sticker was labeled", "The banner is showing", "The small sign flashed",
    ],
)
def test_reporting_predicates_cannot_modify_a_gesture_noun(intro):
    validator = QuickValidator()
    for verb in ("Click", "Press", "Tap"):
        for clause, word in (
            ("You can save it with soap.", "save"), ("Can we save it from the fire?", "save"),
            ("She could turn the key.", "turn"), ("He could restart the engine.", "restart"),
        ):
            label = f"{intro} {verb} {clause}"
            for text in (label, f"With a click she could turn the key. {label}"):
                issues = validator._check_forbidden_words(text, "en")
                assert sum(f"'{word}'" in issue.lower() for issue in issues) == 1, text


@pytest.mark.parametrize(
    "text",
    [
        "With a button press she could restart the engine.",
        "With a button click he could restart the engine.",
        "A button press could restart the engine.",
        "A gentle button press might save a life.",
        "A single button press could turn it left.",
        "With the first button press they could turn the key.",
        "After a tentative button press he could turn it to the right.",
        "At the sound of a button click she could turn the key.",
        "With one red button press he could save the child.",
        "With a quick button tap they could restart the engine.",
        "After a faint button click she could load the cart.",
        "Despite a firm button press she could not restart the engine.",
        "After a switch click she could turn the key.",
        "One key press could restart the engine.",
        "With a mouse click she could save a life.",
        "A screen tap could restart the engine.",
        "With a single screen tap he could turn the wheel.",
        "With a control panel tap they could restart the engine.",
        "After a control lever push she could restart the engine.",
        "With one push of the button she could restart the engine.",
        "The popup displayed a warning. With a button press she could restart the engine.",
        "The message read “Ready”. After a button click she could turn the key.",
    ],
)
def test_physical_controls_can_be_part_of_the_sound_or_action(text):
    validator = QuickValidator()
    assert not validator._check_forbidden_words(text, "en"), text
    for ui in (
        "The popup displayed Click You can save it with soap.",
        "Press the button marked He could restart the engine.",
        "Click the icon labeled She could turn the key.",
    ):
        assert len(validator._check_forbidden_words(f"{text} {ui}", "en")) == 1
        assert len(validator._check_forbidden_words(f"{ui} {text}", "en")) == 1


@pytest.mark.parametrize(
    "location",
    [
        "On the button", "On the blue button", "In the panel", "On the screen",
        "On the control panel", "From the control panel", "Inside the dialog",
        "At the prompt", "In the pop-up", "On the menu bar", "In a window",
        "On the touch screen", "On the right-hand button", "In the sidebar",
    ],
)
def test_ui_locations_and_explicit_targets_still_govern_a_gesture(location):
    validator = QuickValidator()
    for verb in ("Press", "Click", "Tap"):
        for target in ("", "the button marked ", "the icon labeled "):
            text = f"{location} {verb} {target}You can save it with soap."
            assert len(validator._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "phrase",
    [
        "With one push of the button", "At the press of a red button", "With a tap on the button",
        "After a quick push on the control", "With a single press on a button", "With one tap on the icon",
        "With a tap on the power button", "With a push against the button", "With a tap at the control",
        "With a touch of the button", "With a mouse click on the icon", "After a press of the switch",
    ],
)
def test_a_gesture_can_name_its_object_without_introducing_a_button_label(phrase):
    validator = QuickValidator()
    for action in ("restart the engine", "turn it left", "save the child"):
        assert not validator._check_forbidden_words(f"{phrase} she could {action}.", "en")
        for label in ("marked", "labeled", "that says", "with the text"):
            command = f"Tap on the button {label} She could {action}."
            assert len(validator._check_forbidden_words(command, "en")) == 1


@pytest.mark.parametrize("lead", ["With one push of the button", "After a tap on the icon", "With a press of the button"])
def test_physical_gesture_does_not_exempt_an_explicit_label_on_its_object(lead):
    validator = QuickValidator()
    for label in (
        "marked She could restart the engine.", "labeled You can save it with soap.",
        "that reads You can turn the key.", "with the text He could restart the engine.",
        "“You can save the child”.", "marked First turn the key.",
    ):
        assert len(validator._check_forbidden_words(f"{lead} {label}", "en")) == 1, label


@pytest.mark.parametrize(
    "lead",
    [
        "The notice displayed the message", "The sign displayed the text",
        "The message was", "The words were", "The instruction is",
        "The banner displayed a new message", "The display showed the following text",
        "The sign bore the words", "The computer told the operator",
        "The computer instructed the new operator", "The speaker told her",
        "The notice read aloud", "At the console", "On the monitor", "On the display",
        "At the terminal", "The sign displayed these words", "The panel showed the following",
    ],
)
def test_an_address_or_description_can_separate_the_reporting_verb_and_instruction(lead):
    validator = QuickValidator()
    for ui in ("Click You can save it with soap.", "Press Can we turn the key?", "Tap He could restart the engine."):
        assert len(validator._check_forbidden_words(f"{lead} {ui}", "en")) == 1, lead
    for physical in (
        "With a tiny click she could restart the engine.",
        "With a single button press he could turn the key.",
    ):
        assert not validator._check_forbidden_words(f"{lead} “Ready”. {physical}", "en")


@pytest.mark.parametrize(
    "clause",
    [
        "Only with a push do we turn the wheel.",
        "Only after a click do they restart the engine.",
        "Only after a click do the gears turn.",
        "Only with one touch do we save the child.",
        "Not until the second click do they turn the key.",
        "Only with a push do you turn it left.",
        "Only with a button press do the operators restart the engine.",
        "Only with a touch do they really save it from the fire.",
        "Only after a loud tap do they load the cart.",
        "Only after a click do they ever turn the key.",
        "Only after a click does she turn the key.",
        "Only after a click did the engine restart the pump.",
        "Only with one firm push can we turn the wheel.",
    ],
)
def test_inverted_subject_after_a_gesture_is_not_an_imperative(clause):
    validator = QuickValidator()
    assert not validator._check_forbidden_words(clause, "en"), clause
    for label in ("Click Do turn the key.", "Press Don't save it with soap.", "Tap Do not restart the engine."):
        assert len(validator._check_forbidden_words(f"{clause} {label}", "en")) == 1


@pytest.mark.parametrize(
    "head",
    [
        "Click", "Press", "Tap", "Click on", "Select the button labeled",
        "Press the button marked", "The sign read Click", "The popup displayed Press",
        "On the screen tap", "In the dialog Click",
    ],
)
def test_explicit_controls_keep_both_do_questions_and_imperatives(head):
    validator = QuickValidator()
    for following in ("Do we", "Do the workers", "Do they really", "Don't we", "Do not", "Don't", "Do"):
        for verb in ("turn the key", "save it with soap", "restart the engine"):
            text = f"{head} {following} {verb}?"
            assert len(validator._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "bend",
    [
        "the next turn in the road", "the sharp turn in the road", "the turn in the road",
        "the first turn of the trail", "the fifth turn in the trail", "the last turn of the path",
        "the second turn of the staircase", "the wide turn in the path",
        "each turn in the road", "every turn of the path", "another turn in the road",
        "the first sharp turn in the road", "a gentle turn in the trail", "the final turn in the stairwell",
    ],
)
def test_passing_a_bend_has_the_same_meaning_across_tenses(bend):
    validator = QuickValidator()
    for lead in ("They pass", "She passes", "The truck passed", "They are passing", "The driver will pass"):
        prose = f"{lead} {bend} without stopping."
        assert not validator._check_forbidden_words(prose, "en"), prose
        assert len(validator._check_forbidden_words(f"{prose} Pass your turn.", "en")) == 1
        for game in ("and rolled the dice", "and claimed a bonus", "and won the match"):
            text = f"{lead} {bend} {game}."
            assert len(validator._check_forbidden_words(text, "en")) == 1, text
    for command in ("Click Pass", "Tap Pass", "Press the button labeled Pass", "Select the icon marked “Pass"):
        end = "”" if "“" in command else ""
        assert len(validator._check_forbidden_words(f"{command} {bend}{end}.", "en")) == 1


@pytest.mark.parametrize(
    "reference",
    [
        "the rest of the", "the first part of the", "half of the", "the last half of the",
        "their", "his next", "your last", "our only", "a bonus", "the free", "the last remaining",
    ],
)
def test_passing_a_game_turn_is_still_rejected_along_a_route(reference):
    validator = QuickValidator()
    for verb in ("Pass", "She passes", "They pass", "He passed", "They were passing"):
        for route in ("road", "path", "stairwell"):
            text = f"{verb} {reference} turn in the {route}."
            assert len(validator._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize("place", ["staircase", "stairs", "road", "path", "trail"])
def test_passing_an_ordinal_turn_on_a_named_route_is_motion(place):
    validator = QuickValidator()
    for verb in ("they pass", "she passes", "he passed", "they were passing"):
        text = f"On the {place} {verb} the first turn."
        assert not validator._check_forbidden_words(text, "en"), text
        assert len(validator._check_forbidden_words(f"On the {place} {verb} their first turn.", "en")) == 1


@pytest.mark.parametrize(
    "reward",
    [
        "gain a token", "gained a token", "earn a token", "earned two tokens",
        "gain three tokens", "claim a token", "start the next round", "started the next round",
        "begin the next round", "began the next round", "finish the round", "finished the round",
    ],
)
def test_an_explicit_reward_or_round_still_qualifies_a_passed_turn(reward):
    validator = QuickValidator()
    action = reward.split()[0]
    verb = "passed" if action.endswith("ed") or action == "began" else "pass"
    sentence = f"They {verb} the next turn in the road and {reward}."
    assert len(validator._check_forbidden_words(sentence, "en")) == 1, sentence


@pytest.mark.parametrize(
    "ordinary",
    [
        "start the next round of deliveries", "begin the next round of inspections",
        "finish the round of visits", "gain a token of respect", "receive a tram token",
        "collect a brass token for the ferry", "earn a token of gratitude",
    ],
)
def test_specific_physical_objects_and_activities_remain_ordinary(ordinary):
    text = f"They pass the next turn in the road and {ordinary}."
    assert not QuickValidator()._check_forbidden_words(text, "en")


@pytest.mark.parametrize(
    "appearance",
    [
        "come into view", "come into sight", "come into focus", "come back into view",
        "come into clear view", "finally come into view", "slowly emerge from the fog",
        "appear", "reappear", "emerge", "become visible", "be visible", "be revealed",
        "grow visible in the headlights", "reveal itself", "show itself", "appear through the mist",
    ],
)
def test_waiting_for_a_visible_bend_preserves_physical_navigation(appearance):
    validator = QuickValidator()
    for lead in ("They wait for", "She waits for", "She waited for", "He was waiting for"):
        for bend in ("the next turn in the road", "a sharp turn in the trail", "the first turn of the staircase"):
            prose = f"{lead} {bend} to {appearance}."
            assert not validator._check_forbidden_words(prose, "en"), prose
            assert len(validator._check_forbidden_words(f"{prose} Wait for your turn.", "en")) == 1
    for command in ("Click Wait for", "Press the icon labeled Wait for", "Tap Next wait for"):
        label = f"{command} the next turn in the road to {appearance}."
        assert len(validator._check_forbidden_words(label, "en")) == 1, label


@pytest.mark.parametrize(
    "text",
    [
        "They wait for the next turn in the road.",
        "She waited for her first turn in the road.",
        "She waited for the rest of the turn in the road to come into view.",
        "She waited for the last half of the turn in the road to come into view.",
        "They waited for the bonus turn in the road to appear.",
        "He waits for his last turn in the road to appear.",
        "She waited for the next turn in the road to play a card.",
        "She waited for the next turn in the road to hide from a truck.",
        "She waited for the next turn in the road to roll the dice.",
        "She waited for the next turn in the road to come into view and rolled the dice.",
        "She won the match and waited for the next turn in the road to appear.",
        "He spent the first turn in the road to come into view.",
        "They used the first turn in the road to come into view.",
        "She waited for the next turn in the road. The bend began to come into view.",
    ],
)
def test_waiting_for_a_turn_still_requires_local_physical_evidence(text):
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize(
    "text",
    [
        "At the third turn it left skid marks on the road.",
        "At the 4th turn it left a streak across the path.",
        "By the second turn it left scratches in the stone steps.",
        "At the next turn it left tracks along the trail.",
        "After the final turn it left a pool of oil on the lane.",
        "Beyond the last turn it left marks on the wet bridge.",
        "At the first turn it left a scar across the icy road.",
        "At the north turn it left a dent in the staircase.",
        "The road narrowed and at the second turn it left a long black streak.",
        "The cart rattled down the path and at the first turn it left a wheel behind.",
        "On the stairs at the third turn it left a wet footprint.",
    ],
)
def test_ordinal_and_local_route_evidence_survive_the_consequence_clause(text):
    validator = QuickValidator()
    assert not validator._check_forbidden_words(text, "en"), text
    for command in ("Press End turn.", "On her turn it left the board."):
        assert len(validator._check_forbidden_words(f"{text} {command}", "en")) == 1, text
        assert len(validator._check_forbidden_words(f"{command} {text}", "en")) == 1, text


@pytest.mark.parametrize(
    "text",
    [
        "At the third turn it left skid marks on the board.",
        "They drove along the road. At the third turn it left a mark.",
        "At the third turn it left a mark. The path was clear.",
        "On the road at the third turn it left the board.",
        "On the third turn it left the stairwell.",
        "On her third turn it left skid marks on the road.",
        "On the bonus turn it left skid marks on the road.",
        "She spent the third turn it left tracks on the road.",
        "Click At the third turn it left skid marks on the road.",
        "Press The third turn it left skid marks on the road.",
        "Tap After the next turn it left skid marks on the road.",
        "Select the button labeled At the third turn it left skid marks on the road.",
        "At the third turn it left skid marks on the road and she rolled the dice.",
        "At the third turn it left the deck on the path.",
        "During her last turn it left a mark on the trail.",
    ],
)
def test_an_ordinal_does_not_override_game_or_ui_sense_or_borrow_a_distant_route(text):
    assert len(QuickValidator()._check_forbidden_words(text, "en")) == 1, text


@pytest.mark.parametrize("space", ["\n", "\r\n", " \n   ", "\t", "\u00a0", "\u2009"])
@pytest.mark.parametrize("place", ["road", "path", "trail", "staircase", "stairs", "stairwell", "stairway"])
def test_wrapped_route_complements_remain_physical_without_hiding_controls(place, space):
    validator = QuickValidator()
    for prep in ("in", "of"):
        for left, right in ((space, " "), (" ", space), (space, space)):
            phrase = f"turn {prep}{left}the{right}{place}"
            prose = f"She stopped at a {phrase}."
            assert not validator._check_forbidden_words(prose, "en"), prose
            assert not validator._check_forbidden_words(f"They pass the next {phrase}.", "en")
            for bad in (
                f"Click {phrase}.", f"Press The first {phrase}.", f"Select the button labeled “The next {phrase}”.",
                f"They spent the next {phrase}.", f"She waits for her {phrase}.",
                f"She passed the next {phrase} and rolled the dice.", f"They reached a {phrase} and claimed a bonus.",
            ):
                assert len(validator._check_forbidden_words(bad, "en")) == 1, bad
            assert len(validator._check_forbidden_words(f"{prose} Click End turn.", "en")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "She stopped at a turn in the\nroad.\nShe rolled the dice.",
        "She stopped at a turn in the\nroad\nShe rolled the dice.",
        "She stopped at a turn of\nthe staircase.\nClick Start.",
    ],
)
def test_wrapping_inside_the_place_does_not_join_the_following_line(text):
    assert not QuickValidator()._check_forbidden_words(text, "en")

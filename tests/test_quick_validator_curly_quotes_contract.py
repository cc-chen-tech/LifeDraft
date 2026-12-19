"""QuickValidator Chinese Curly Quotes Contract Test

验证中文弯引号（“ ” ‘ ’）内的对话内容
不会被人称一致性检查误判为叙事人称错误。
Layer 3: 契约测试 — 弯引号处理行为约定。
"""

from src.ai.quick_validator import QuickValidator, quick_validate_story
import pytest

pytestmark = [pytest.mark.unit]



class TestQuickValidatorCurlyQuotesContract:
    """中文弯引号对话契约测试"""

    def test_curly_quotes_first_person_allowed(self):
        """弯引号内的「我」不应被误判为第一人称叙事"""
        validator = QuickValidator()
        story = "她微笑着说：“我今天很开心，我觉得很幸福。” 他点了点头。"
        result = validator.validate(story, language="zh")
        assert result.passed is True
        assert not any("第一人称" in issue for issue in result.issues)

    def test_curly_quotes_second_person_allowed(self):
        """弯引号内的「你」不应被误判为第二人称叙事"""
        validator = QuickValidator()
        story = "老师严厉地说：“你怎么又没做作业？” 学生低下了头。"
        result = validator.validate(story, language="zh")
        assert result.passed is True
        assert not any("第二人称" in issue for issue in result.issues)

    def test_mixed_quotes_all_allowed(self):
        """混合使用直引号和弯引号的对话都应被正确处理"""
        validator = QuickValidator()
        story = '他问："你好吗？" 她回答：“我很好，谢谢。”'
        result = validator.validate(story, language="zh")
        assert result.passed is True

    def test_single_curly_quotes_allowed(self):
        """单弯引号内的对话也应被正确处理"""
        validator = QuickValidator()
        story = "他心想：‘我一定要成功。’ 然后迈出了步伐。"
        result = validator.validate(story, language="zh")
        assert result.passed is True

    def test_outside_curly_quotes_still_detected(self):
        """弯引号外的人称仍应被检测"""
        validator = QuickValidator()
        story = "我今天去了公园。“天气真好。”"
        result = validator.validate(story, language="zh")
        assert result.passed is False
        assert any("第一人称" in issue for issue in result.issues)

    def test_convenience_function_with_curly_quotes(self):
        """quick_validate_story 便捷函数也应正确处理弯引号"""
        story = "他对她说：“你是我的唯一。” 然后转身离去。"
        result = quick_validate_story(story, language="zh")
        assert result.passed is True


class TestQuickValidatorCurlyQuotesEdgeCases:
    """弯引号边界情况测试"""

    def test_nested_curly_quotes(self):
        """嵌套弯引号应被正确处理"""
        validator = QuickValidator()
        story = "他引用道：“古人云：‘我生也有涯’，此乃真理。”"
        result = validator.validate(story, language="zh")
        assert result.passed is True

    def test_multiple_curly_quote_pairs(self):
        """多组弯引号应全部被过滤"""
        validator = QuickValidator()
        story = "“你来了？”他问。" "“我来了。”她答。" "“为什么？”" "“因为我想你。”"
        result = validator.validate(story, language="zh")
        assert result.passed is True

    def test_curly_quotes_with_punctuation(self):
        """弯引号与标点混用应正确过滤"""
        validator = QuickValidator()
        story = "他喊道：“你，给我站住！” 我愣在原地。"
        result = validator.validate(story, language="zh")
        # "我"在弯引号外（空格后），应被检测到
        assert result.passed is False
        assert any("第一人称" in issue for issue in result.issues)


@pytest.mark.parametrize('story', [
    '他说，我要做岳飞那样的人。祖母笑了。',
    '他在梦里对自己说，我要去那里。然后他醒了。',
    '她心想，我得先核对账册。她拿起了笔。',
])
def test_attributed_unquoted_speech_is_not_first_person_narration(story):
    from src.ai.harness.validators import validate_third_person
    assert QuickValidator()._check_perspective_consistency(story, 'zh') == []
    assert validate_third_person(story, {})[0]


@pytest.mark.parametrize('story', [
    '他说，我要做岳飞那样的人。我走出了房间。',
    '我心想，我得先核对账册。我走进房间。',
    '我突然说，我得离开。我走出了房间。',
])
def test_attributed_speech_does_not_hide_first_person_narration(story):
    from src.ai.harness.validators import validate_third_person
    assert QuickValidator()._check_perspective_consistency(story, 'zh')
    assert not validate_third_person(story, {})[0]


@pytest.mark.parametrize(
    "story",
    [
        "Mara read the letter.\n\n'To whoever finds this—\n\nI sealed the dome. I kept the chart.\n\n—E. Voss, Astronomer'\n\nShe folded it.",
        "Inside was a single sheet of paper.\n\n'To whoever finds this key—\n\nI never made a second key. It's late.\n\n—E. Voss'\n\nShe waited.",
        "The note was in faded ink:\n\n“Dear Mara,\n\nI miss the sea.\n\n—Leo”\n\nShe waited.",
        "The letter was handwritten in blue ink.\n\n*To the next keeper—*\n\n*I have left the records.*\n\n*I am sorry.*\n\nMara looked up.",
        "The handwriting was small and upright.\n\n*If you are reading this, I have gone.*\n\nShe read on.\n\n*I kept the chart.*",
        "She unfolded the letter.\n\n*I want to tell you something.*\n\nHer thumb pressed the paper flat.\n\n*I wrote to the council.*",
        "‘I won't go,’ she said. 'I didn't ask,' he answered.",
        "Mara whispered, 'I can't see it.'",
        "‘I can’t stay,’ he said. ‘I’m sorry.’",
        "He said, 'I’ll try.' She replied, 'I know.'",
        "She opened the letter.\r\n\r\n_If you find this, I am safe._",
        "She read the note.\n\n*I was never here.*",
        "Mara read the note.\n\n‘Dear Mara,\n\nI cannot stay.\n\n—E. Voss.’\n\nShe waited.",
        "Mara read the letter.\n\n*I left.*\n\nShe looked up. She read on.\n\n*I am sorry.*",
        "A sheet of paper fell out.\n\n‘Dear Mara,\nI can’t stay.\n—E. Voss’",
    ],
)
def test_bounded_english_letters_and_dialogue_are_character_speech(story):
    assert quick_validate_story(story, language="en").passed
    for text in ("I ran home.\n\n" + story, story + " I walked away."):
        assert any(
            "first-person" in issue for issue in quick_validate_story(text, language="en").issues
        )


@pytest.mark.parametrize(
    "story",
    [
        "Mara dropped a letter. I opened it.",
        "*I walked home.*",
        "_I walked home._",
        "She burnt the letter.\n\n*I walked home.*",
        "She posted the letter.\n\n*I walked home.*",
        "She traced the letter X.\n\n*I walked home.*",
        "He saw the note in the distance.\n\n*I walked home.*",
        "He picked up a sheet of paper.\n\n*I walked home.*",
        "His note was blank.\n\n*I was there.*",
        "She read the letter.\n\n*He waited.*\n\nThe paper burned.\n\n*I walked home.*",
        "She read the letter.\n\n*I sealed it.*\n\nI went home.",
        "She read the letter.\n\n*I sealed it.\n\nI went home.",
        "Mara's book was open. I couldn't see it.",
        "He said, 'I waited. I went home.",
        "The document read:\n\n'To whoever finds this—\n\nI opened it.\n\nShe never closed it.",
        "The keeper’s note was brief. I didn’t see it.",
        "Mara opened the letter.\n\n‘Dear Mara,\n\nI cannot stay.\n\n—Leo’\n\nI stood up.",
        "He pointed at the paper.\n\nI waited.\n\nShe unfolded it.",
        "He read a letter.\n\n*I stayed.*\n\nMara left the house.\n\n*I took the boat.*",
        "'I was here,' he said. I couldn't wait.",
        "“Hello.\nI walked home.\n”",
        "He said, 'I waited. I couldn't leave.",
        "She read a letter.\n\n'Dear Mara,\n\nI stayed.'\n\nI ran.\n\n—Leo'",
        "Mara opened the letter.\n\n‘Dear Mara,\n\nI went home.\n\n—Leo'",
        "She read a letter.\n\n*I waited.* Then I left. *I returned.*",
        "She read a letter.\n\n*I waited.*\n\nI walked home.",
        "He took a note of her name.\n\n*I left.*",
        "Mara read on the train.\n\n*I walked home.*",
        "Mara read the letter.\n\n*I waited.*\n\n*—E. Voss*\n\n*I walked home.*",
        "Mara read the letter.\n\n*I waited.*\n\n*—E. Voss.*\n\n*I walked home.*",
        "Mara read the note.\n\n_I left._\n\n_Yours, Leon._\n\n_I walked home._",
        "Mara read the note.\n\n_I left._\n\n_Sincerely, Leon!_\n\n_I walked home._",
        "He read the letter.\n\n*I left.*\n\n*—E. Voss, keeper of the light.*\n\n*I ran.*",
        "He read the letter.\n\n*I left.*\n\n*Yours truly, Leon…*\n\n*I ran.*",
        "Mara read the letter.\n\n*I left.*\n\n*—E. Voss, Astronomer.*\n\n*I ran.*",
        "He opened the note.\n\n_I waited._\n\n_Yours, Leon_\n\n_I walked home._",
        "The menu was handwritten.\n\n*I left the restaurant.*",
        "His jacket was the color of faded ink.\n\n*I left.*",
        "She pointed at the edge of the paper.\n\n*I left.*",
        "Mara read on.\n\n*I walked home.*\n\n*I found the key.*",
        "He read on the porch.\n\n*I entered the house.*",
        "Mara read the letter.\n\n*I had to go.*\n\nShe read on the train.\n\n*I left.*",
        "Mara read the letter.\n\n*I waited.*\n\nShe went home.\n\nShe read on.\n\n*I left.*",
        "She read the letter.\n\n*I am sorry.*\n\nShe read on.\n\n*I stayed.*\n\nI walked home.",
        "I read the letter.\n\n*I waited.*",
        "He stood.\n\n'Dear Mara,\nI waited.\n—Leo. I ran.'",
    ],
)
def test_a_document_cue_cannot_excuse_unattributed_first_person(story):
    assert any(
        "first-person" in issue for issue in quick_validate_story(story, language="en").issues
    )


def test_character_letters_still_run_other_story_checks():
    story = "Mara read the letter.\n\n*I waited. Click the Save button.*"
    assert any(
        f.code == "FORBIDDEN_META_WORD"
        for f in quick_validate_story(story, language="en").hard_findings
    )

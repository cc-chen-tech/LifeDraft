"""QuickValidator Chinese Curly Quotes Contract Test

验证中文弯引号（“ ” ‘ ’）内的对话内容
不会被人称一致性检查误判为叙事人称错误。
Layer 3: 契约测试 — 弯引号处理行为约定。
"""

from src.ai.quick_validator import QuickValidator, quick_validate_story
import pytest

from tests.compare_story_signals import control_words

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


@pytest.mark.parametrize(
    "story",
    [
        "The handwriting was narrow.\n\n*If you are reading this, I am gone.*\n\n"
        "Her stomach tightened. Its shadow lay across the water like a closed eyelid.\n\n"
        "*I am only asking you to look.*\n\nThe letter was signed with a single initial.",
        "She opened the letter.\n\n*I left the key.*\n\nMara lowered the letter and looked out.\n\n"
        "She read the last lines twice.\n\n*I kept it for a reason.*\n\n*I cannot ask for more.*",
        "She unfolded a single sheet of letterhead.\n\n*To whoever finds this—*\n\n"
        "*If you are reading this, I am gone.*\n\n*I did my best.*\n\n*—Elias Voss, Caretaker*",
        "A folded sheet lay on the desk.\n\n_Dear Mara,_\n\n_I kept your secret._\n\n_Yours, Leo._",
        "She found a note.\n\n*Dear Mara,*\n\n*I cannot stay.*\n\n*—E. Voss*",
    ],
)
def test_english_excerpts_can_resume_with_a_confirmed_ending_or_reading_cue(story):
    assert quick_validate_story(story, language="en").passed
    for outside in (story + "\n\nI went home.", "I ran.\n\n" + story):
        assert any("first-person" in s for s in quick_validate_story(outside, language="en").issues)


@pytest.mark.parametrize(
    "story",
    [
        "*Dear Mara,*\n\n*I left.*",
        "*Dear Mara,*\n\n_I waited._\n\n*—Leo*",
        "*Dear Mara,*\n\n*I waited.*\n\n*—Leo. I left.*\n\n*—Alice*",
        "*Dear Mara,*\n\n*I waited. “After dusk.”*\n\n*—Leo*",
        "She read the letter.\n\n*I left.*\n\nHer heart sank.\n\n*I miss you.*",
        "She read the letter.\n\n*I left.*\n\nHer heart sank.\n\n*I left.*\n\nThe letter was signed.",
        "She read the letter.\n\n*I left.*\n\nHer heart sank.\n\n*I miss you.*\n\n"
        "The letter was signed.\n\n*I walked out.*",
        "She read the letter.\n\n*I left.*\n\nMara lowered the letter.\n\n"
        "She read the last lines twice. I walked out.\n\n*I waited.*",
        "She read the letter.\n\n*I left.*\n\nShe lowered the letter and put it away.\n\n"
        "She read the last lines.\n\n*I waited.*",
        "She read the letter.\n\n*I left.*\n\nHer heart sank. She burned the letter.\n\n"
        "*I miss you.*\n\nThe letter was signed.",
        "*Dear Mara,*\n\n*I stayed.*\n\nShe walked home.\n\n*—Leo*",
        "*Dear Mara,*\n\nI waited.\n\n*—Leo*",
        "*Dear Mara,*\n\n*I left.*\n\n*—Leo*\n\n*I overslept.*",
        "*Dear Mara,*\n\n*I left.*\n\n*—Leo. I ran.*",
        "She read the last lines twice.\n\n*I ran home.*",
        "Mara read the letter.\n\n*I am safe.*\n\nShe put the letter away.\n\n*I waited.*",
        "Mara read the letter.\n\n*I left.*\n\nHe went home.\n\n*I arrived.*",
        "Her stomach tightened.\n\n*I left.*\n\nThe letter was signed with one initial.",
        "She read the letter.\n\n*I waited.*\n\nI walked out.\n\n*I miss you.*\n\nThe letter was signed.",
        "She closed her book.\n\nShe read the final lines.\n\n*I waited.*",
        "She read the letter.\n\n*I left.*\n\nShe burned it.\n\n*I miss you.*\n\nThe letter was signed.",
        "She read the letter.\n\n*I left.*\n\n*—Leo. I walked home.*",
        "She read the note and put it away.\n\n*I stayed.*",
        "She read the letter.\n\n*I left.*\n\nShe burned it. She read on.\n\n*I walked home.*",
        "She read the letter.\n\n*I left.*\n\nHer heart sank. She closed the note.\n\n"
        "*I miss you.*\n\nThe letter was signed.",
    ],
)
def test_english_excerpt_requires_evidence_and_cannot_hide_a_narrator(story):
    assert any("first-person" in s for s in quick_validate_story(story, language="en").issues)


_LETTER = "“致打开这扇门的人：\n\n我是当年的值班员。\n\n封台之前，我把星图留给你了。\n\n周明远”"


@pytest.mark.parametrize(
    "intro",
    [
        "林岚打开信封，信纸泛黄。",
        "她拆开了信封。",
        "她展开信纸，上面写道：",
        "林岚蹲在天文台台阶上，把信纸展开。海风从坡下卷上来，纸角扑簌簌地抖。",
        "她将这封信轻轻展开。",
        "她把那张信纸摊开了。",
        "林岚把信封拆开，上面写着：",
        "他把信读完了。",
    ],
)
@pytest.mark.parametrize("separator", ["\n", "\n\n", "\r\n"])
def test_chinese_signed_excerpt_is_not_first_person_narration(intro, separator):
    letter = _LETTER.replace("\n\n", separator)
    story = separator.join((intro, letter, "林岚合上信纸，推开门。"))
    assert quick_validate_story(story, language="zh").passed
    for contaminated in ("我迟到了。\n" + story, story + "\n我转过身。"):
        result = quick_validate_story(contaminated, language="zh")
        assert any("第一人称" in issue for issue in result.issues)


@pytest.mark.parametrize(
    "intro,letter",
    [
        ("林岚站在天文台前。", _LETTER),
        ("她没有把信纸展开。", _LETTER),
        ("她不肯将这封信轻轻展开。", _LETTER),
        ("他还没来得及把信封拆开。", _LETTER),
        ("她拒绝再把信纸摊开。", _LETTER),
        ("她没能把信纸打开。", _LETTER),
        ("她并未将这封信拆开。", _LETTER),
        ("她把信纸展开前停了手。", _LETTER),
        ("她把信纸展开，又把信纸收起。", _LETTER),
        ("她展开信纸，又将这封信烧掉了。", _LETTER),
        ("她打算把信封拆开。", _LETTER),
        ("她把信封放在桌上。", _LETTER),
        ("她把信息展开。", _LETTER),
        ("她把信纸展开。\n远处传来了脚步声。", _LETTER),
        ("她把信纸展开。", _LETTER.replace("周明远”", "")),
        ("林岚收起信纸。", _LETTER),
        ("林岚打开信封，然后烧掉了信纸。", _LETTER),
        ("她没有拆开信封。", _LETTER),
        ("她拆开信封。\n窗外天亮了。", _LETTER),
        ("她拆开信封。", _LETTER.replace("致打开这扇门的人：", "你好，")),
        ("她拆开信封。", _LETTER.replace("周明远”", "")),
        ("她拆开信封。", _LETTER.replace("周明远”", "我回家了”")),
        ("她拆开信封。", _LETTER.replace("周明远”", "再见”")),
        ("她拆开信封。", _LETTER.replace("周明远”", "回头见”")),
        ("她拆开信封。", _LETTER.replace("周明远”", "周末再见”")),
        ("她拆开信封。", _LETTER.replace("周明远”", "周明远写道。”")),
        ("她拆开信封。", _LETTER.replace("周明远”", "周明远”她笑了。")),
        ("她拆开信封。", _LETTER.replace("值班员。", "值班员。”\n我转过身。")),
        ("她拆开信封。", _LETTER.replace("之前，", "之前，“")),
        ("她拆开信封。", _LETTER.replace("周明远", ("离开了。\n" * 25) + "周明远")),
        ("她拆开信封。", _LETTER.replace("我是", "“我是")),
    ],
)
def test_ambiguous_multiline_quote_cannot_mask_first_person_narration(intro, letter):
    result = quick_validate_story(intro + "\n" + letter, language="zh")
    assert any("第一人称" in issue for issue in result.issues)


def test_signed_letter_does_not_disable_other_story_checks():
    story = "她展开信纸。\n" + _LETTER.replace("当年的值班员", "当年的值班员。玩家，周师傅拿来了钥匙。周师傅等在门口")
    result = quick_validate_story(story, language="zh", available_people=["林岚"])
    assert {f.code for f in result.hard_findings} == {"HIGH_CONFIDENCE_UNKNOWN_PERSON"}
    assert "ambiguous_meta_word" in result.warnings
    explicit = quick_validate_story(story.replace("玩家，", "玩家，请点击存档。"), language="zh", available_people=["林岚"])
    assert {"FORBIDDEN_META_WORD", "HIGH_CONFIDENCE_UNKNOWN_PERSON"} <= {
        f.code for f in explicit.hard_findings
    }
    assert not any("第一人称" in issue for issue in result.issues)


@pytest.mark.parametrize(
    "signature,valid",
    [
        ("—Elias Vane, Keeper, 1983", True),
        ("—E. Vane, 1921.", True),
        ("Yours, Leon, 2004", True),
        ("—Elias Vane, Keeper, 198", False),
        ("—Elias Vane, 1983 I Left", False),
        ("—I, 1983", False),
        ("—1983", False),
        ("—Leon, 1983. I ran.", False),
    ],
)
def test_letter_signature_year_preserves_narration_boundary(signature, valid):
    letter = f"She opened the letter.\n\n“To whoever finds this key—\n\nI was the last keeper.\n\n{signature}”"
    check = QuickValidator()._check_perspective_consistency
    assert bool(check(letter, "en")) is not valid
    assert check(letter + "\n\nI walked home.", "en")
    assert check(letter.replace("To whoever", "Whoever"), "en")
    assert check(letter[:-1], "en")
    assert control_words(letter.replace("I was", "End your turn. I was"))

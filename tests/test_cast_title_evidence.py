"""A surname-shaped fragment is not enough evidence to replace a chapter."""

import pytest

from src.ai.quick_validator import quick_validate_story
from src.ai.story_validation import FindingSeverity
from tests.story_round_transport import round_settings, round_transport
from tests.test_listening_context import _OPTIONS, _REVIEW


pytestmark = pytest.mark.unit
_CAST = ["林岚", "周谨"]


@pytest.mark.parametrize("story", [
    "新郎叔父从后排站了起来，把座位让给老人。",
    "林岚感谢医生安排了手术。",
    "说到这里时姐姐忽然笑了起来。",
    "天快亮时哥哥已经出门了。",
    "她向家里报了平安，又走回来感谢医生。",
    "读完信时姐姐没说话，放下信时姐姐哭了。",
])
def test_unproven_word_boundary_can_warn_without_exposing_text(story):
    result = quick_validate_story(story, available_people=_CAST)
    assert result.passed, result.issues
    assert [(f.code, f.severity) for f in result.findings] == [
        ("POSSIBLE_UNKNOWN_PERSON", FindingSeverity.WARNING)
    ]
    assert not any(story[i:i + 2] in result.warnings[0] for i in range(len(story) - 1))


@pytest.mark.parametrize("story,alias", [
    ("郎叔把礼物放在案上。", "郎叔"),
    ("林岚请谢医生安排手术。", "谢医生"),
    ("林岚去找钱老板签署合同。", "钱老板"),
    ("不久周医生接管了诊所。", "周医生"),
    ("那天王哥说：“钥匙交给我。”", "王哥"),
    ("她回到店里：“陈姐，门开着。”", "陈姐"),
    ("她把礼物交给时姐。", "时姐"),
    ("周谨去找吴姨拿钥匙。", "吴姨"),
    ("她正在向李经理汇报。", "李经理"),
    ("她抬起了头，随后王哥开了口。", "王哥"),
    ("她再三感谢医生，谢医生却已经走远了。", "谢医生"),
    ("她等到天黑才回家。这时赵叔举起了手。", "赵叔"),
    ("新郎叔父开了门，郎叔从外面挤了进来。", "郎叔"),
    ("下午马老板接管了铺子。", "马老板"),
    ("下午马老板亲自接管了铺子。", "马老板"),
    ("傍晚王经理说：“钥匙交给我。”", "王经理"),
    ("林岚去找李叔叔取收据。", "李叔"),
    ("门口的牌子写着明早吴姨分配工作。", "吴姨"),
    ("她给陈平医生送去锦旗，又请平医生写了封信。", "平医生"),
])
def test_an_independent_role_still_requires_an_authorized_name(story, alias):
    result = quick_validate_story(story, available_people=_CAST + ["陈平"])
    assert not result.passed
    assert any(f.code == "HIGH_CONFIDENCE_UNKNOWN_PERSON" and alias in f.message for f in result.hard_findings)


def test_advisory_keeps_normal_review_options_and_the_original_draft():
    story = "林岚到店里时姐姐已经等了半个小时。她递上修表单，店主把收据撕成了两半。"
    with round_settings(), round_transport(story, _REVIEW, _OPTIONS) as session:
        generate, args, tracker, calls, chunks = session
        event = generate(**args)
        assert chunks == [story] == [event.event_description]
        assert tracker.prose_calls == tracker.validation_calls == tracker.option_calls == 1
        assert len(calls) == 3
        assert all(story in call["messages"][1]["content"] for call in calls[1:])


def test_option_screen_preserves_kinship_but_never_assigns_a_new_relationship():
    from src.ai.models import EventOption, GameEvent
    from src.ai.option_generator import OptionGenerator
    from src.ai.round_options import RoundOptionRecovery

    story = "林岚听见新郎叔父的敲门声。"
    menu = RoundOptionRecovery(story, "zh", None, _CAST)
    original = EventOption(text="先问新郎叔父有没有见到收据", effects={"mood": 1})
    injected = EventOption(text="询问新郎叔父", effects={"relationships": {"郎叔": 1}})
    renamed = EventOption(text="请郎叔把收据带过来", effects={"mood": 1})
    assert menu.screen([original, injected, renamed]) == [original]
    assert menu.reasons == ["option_cast", "option_cast"]
    event = GameEvent(event_description=story, options=[original, injected, renamed])
    assert len(OptionGenerator.validate_options_consistency(event, story, _CAST)) == 1
    assert not OptionGenerator.validate_options_consistency(event, story, _CAST + ["郎叔"])
    assert not OptionGenerator.validate_options_consistency(event, story + "郎叔也在。", _CAST)


@pytest.mark.parametrize("story,person,alias", [
    ("林岚请陈平医生安排手术。", "陈平", "平医生"),
    ("李叔叔把信交给了林岚。", "李叔叔", "李叔"),
])
def test_only_the_complete_authorized_name_receives_a_score(story, person, alias):
    from src.ai.models import EventOption
    from src.ai.round_options import RoundOptionRecovery

    menu = RoundOptionRecovery(story, "zh", None, _CAST + [person])
    correct, invalid = [
        EventOption(text="仔细核对单据", effects={"relationships": {name: 1}})
        for name in (person, alias)
    ]
    assert menu.screen([correct, invalid]) == [correct]
    assert menu.reasons == ["option_cast"]


def test_local_segmenter_is_lazy_bounded_and_a_missing_dictionary_does_not_reject_plain_words(monkeypatch):
    from src.game import world_projection_coverage

    seen = []

    def absent(text):
        seen.append(text)
        return ()

    monkeypatch.setattr(world_projection_coverage, "_pos_tokens", absent)
    assert quick_validate_story("林岚把收据放好。", available_people=_CAST).passed
    assert not quick_validate_story("陈姐把收据放好。", available_people=_CAST).passed
    assert not seen
    ordinary = "新郎叔父去取收据，回家时姐姐已走。"
    assert quick_validate_story(ordinary, available_people=_CAST).passed
    assert seen == [ordinary]
    assert not quick_validate_story("林岚把收据交给陈姐。", available_people=_CAST).passed

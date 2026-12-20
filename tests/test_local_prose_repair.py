"""Application-owned local edits must preserve the rest of the draft verbatim."""

import json

import pytest

from src.ai.local_prose_repair import local_repair

pytestmark = pytest.mark.unit

_UI = "FORBIDDEN_META_WORD"
_ERA = "ERA_MISMATCH"


def _span(story, evidence, code=_UI):
    start = story.index(evidence)
    return start, start + len(evidence), code


def _no_request(prompt):
    pytest.fail("An independent instruction or unsafe edit must cost no request")


@pytest.mark.parametrize(
    "draft,evidence,expected",
    [
        ('"Turn the key." Click End Turn.', "End Turn", '"Turn the key."'),
        ("End your turn.  The lock gave.", "turn", "The lock gave."),
        ("The lock gave. Press Save. She ran.", "Save", "The lock gave. She ran."),
        ("A bell rang.\n\nChoose Level.\n\nShe ran.", "Level", "A bell rang.\n\nShe ran."),
        ("Fog fell. Select the next level.", "level", "Fog fell."),
        ('He nodded. Click "End Turn".', "Turn", "He nodded."),
        ("她把信存档。点击存档。她走了。", "点击存档", "她把信存档。她走了。"),
        ("“快走！”点击存档。", "存档", "“快走！”"),
        ("点击“存档”。“别怕。”她推开门。", "存档", "“别怕。”她推开门。"),
    ],
)
def test_removes_only_a_standalone_instruction(draft, evidence, expected):
    language = "en" if draft.isascii() else "zh"
    assert (
        local_repair(draft, spans=[_span(draft, evidence)], language=language, replace=_no_request)
        == expected
    )


def test_independent_instructions_use_original_offsets_and_preserve_whitespace():
    draft = "Click New Game. She waited.\r\n\r\n  The bell rang. Select Level. End your turn."
    spans = [_span(draft, token) for token in ("turn", "Game", "Level")]
    assert (
        local_repair(draft, spans=spans, language="en", replace=None)
        == "She waited.\r\n\r\n  The bell rang."
    )


@pytest.mark.parametrize(
    "draft,evidence",
    [
        ("End your turn.", "turn"),
        ("A crack. End your turn and the clock will strike. A hush.", "turn"),
        ('"Hold on. End your turn. Wait," she said.', "turn"),
        ('"Click End Turn." She laughed.', "Turn"),
        ("天亮了。“点击存档。”", "存档"),
        ("她说：“别动。点击存档。等我。”天亮了。", "存档"),
        ("她低声说：“点击存档。”他走了。", "存档"),
        ("她打开木箱，点击存档，取出腰牌。天亮了。", "存档"),
    ],
)
def test_never_empties_a_story_or_deletes_dialogue_or_embedded_prose(draft, evidence):
    language = "en" if draft.isascii() else "zh"
    assert (
        local_repair(draft, spans=[_span(draft, evidence)], language=language, replace=None) is None
    )


def test_era_edit_is_one_bounded_request_and_preserves_untargeted_text():
    before = "不应发送的开篇。" + "雨打在帐上。" * 25 + "守将默许他相机行事。\r\n\r\n  "
    after = "\t他收好卷轴。" + "风声更紧。" * 25 + "不应发送的结尾。"
    sentence = "于谦拿出相机拍了一张照片。"
    draft = before + sentence + after
    spans = [_span(draft, "拿出相机", _ERA), _span(draft, "照片", _ERA)]
    requests = []

    def correct(prompt):
        requests.append(prompt)
        return "于谦取笔画下城门的形制。"

    repaired = local_repair(
        draft, spans=spans, language="zh", replace=correct, protected_prefix=before
    )
    assert repaired == before + "于谦取笔画下城门的形制。" + after
    (prompt,) = requests
    assert "时代" in prompt and sentence in prompt
    assert "相机行事" in prompt and "收好卷轴" in prompt
    assert "不应发送" not in prompt


def test_same_word_in_one_sentence_identifies_only_the_conflicting_occurrence():
    draft = "点击存档。雨更大了。他本想相机行事，却从怀里掏出相机。城门开了。"
    start = draft.rindex("相机")

    def edit(prompt):
        data = json.loads(prompt.split("\n", 1)[1])
        ((offset, term),) = data["issues"][_ERA]
        target = data["target"]
        assert target[offset : offset + len(term)] == term == "相机"
        return target[:offset] + "腰牌" + target[offset + len(term) :]

    spans = [_span(draft, "存档"), (start, start + 2, _ERA)]
    assert local_repair(draft, spans=spans, language="zh", replace=edit) == (
        "雨更大了。他本想相机行事，却从怀里掏出腰牌。城门开了。"
    )


@pytest.mark.parametrize(
    "code,offending,evidence,repaired",
    [
        (_UI, "She hid the key and clicked Save.", "Save", "She hid the key."),
        ("no_meta_narration", "The story begins as the fog lifts.", "story", "The fog lifts."),
        (_ERA, "She took out a phone.", "phone", "She unfolded a map."),
    ],
)
def test_one_embedded_correction_and_two_free_removals_are_composed_once(
    code, offending, evidence, repaired
):
    draft = f"Press Load. She waited. {offending} She ran. Click End Turn."
    requests = []

    def edit(prompt):
        requests.append(prompt)
        return repaired

    spans = [_span(draft, evidence, code), _span(draft, "Load"), _span(draft, "Turn")]
    result = local_repair(draft, spans=spans, language="en", replace=edit)
    assert result == f"She waited. {repaired} She ran."
    (prompt,) = requests
    assert offending in prompt and "sentence" in prompt
    assert "Press Load" not in prompt and "Click End Turn" not in prompt


@pytest.mark.parametrize(
    "draft,locations,prefix",
    [
        ("Noon. Click End Turn.", [], ""),
        ("Noon. Click End Turn.", [("Turn", "UNKNOWN")], ""),
        ("Noon. Click End Turn.", [("Turn", _UI)], "Dawn."),
        ("Noon. Click End Turn.", [("Turn", _UI)], "Noon. Click"),
        ("Noon. She used a phone.", [("phone", _ERA)], "Noon. She"),
        ("She used a phone.", [("phone", _ERA)], ""),
        ("She used a phone. Press Save.", [("phone", _ERA), ("Save", _UI)], ""),
        ("Before. A phone rang. She took a photo.", [("phone", _ERA), ("photo", _ERA)], ""),
        ("Before. A phone rang", [("phone", _ERA)], ""),
        ("Before. " + "fear " * 180 + "phone.", [("phone", _ERA)], ""),
        ("Before. A phone rang. She ran.", [("rang. She", _ERA)], ""),
    ],
)
def test_unsafe_or_unbounded_targets_are_refused_without_spending_a_request(
    draft, locations, prefix
):
    spans = [_span(draft, phrase, code) for phrase, code in locations]
    assert (
        local_repair(
            draft, spans=spans, language="en", replace=_no_request, protected_prefix=prefix
        )
        is None
    )


@pytest.mark.parametrize("bounds", [(-1, 2), (0, 0), (1, 0), (2, 500), (5, 6)])
def test_bad_offsets_do_not_authorize_an_edit(bounds):
    assert (
        local_repair(
            "Click End Turn. She ran.", spans=[(*bounds, _UI)], language="en", replace=_no_request
        )
        is None
    )


@pytest.mark.parametrize(
    "reply",
    [
        "",
        "    ",
        "She checked",
        "She checked a map...",
        "!",
        "She used a phone.",
        "She checked a map. Night fell.",
        "Dawn broke. She checked a map. She left.",
        "She checked a map\nbefore leaving.",
        "She left.",
        "DAWN BROKE!",
        "Correction: She checked a map.",
        "<target>She checked a map</target>.",
        "She checked a map " + "very " * 120 + "carefully.",
    ],
)
def test_invalid_or_duplicated_response_is_never_delivered_or_retried(reply):
    draft = "Dawn broke. She used a phone. She left."
    requests = []

    def propose(prompt):
        requests.append(prompt)
        return reply

    assert (
        local_repair(draft, spans=[_span(draft, "phone", _ERA)], language="en", replace=propose)
        is None
    )
    assert len(requests) == 1


@pytest.mark.parametrize(
    "draft,expected",
    [
        ("Press Save.\r\n\r\n    A bell rang.", "    A bell rang."),
        ("Silence.\n\nPress Save.\n\n    A bell rang.", "Silence.\n\n    A bell rang."),
        ("He said, “I heard ‘Wait. Press Save. Go.’ That was all.”", None),
        ("“有人说，‘别动。Press Save. 等我。’我会照做。”", None),
        ("!! Press Save.", None),
    ],
)
def test_removing_a_line_keeps_following_indentation_and_never_strips_nested_speech(
    draft, expected
):
    assert (
        local_repair(draft, spans=[_span(draft, "Save")], language="en", replace=_no_request)
        == expected
    )


def test_non_integer_offsets_do_not_authorize_an_edit():
    draft = "Press Save. She ran."
    assert local_repair(draft, spans=[(1.5, 4, _UI)], language="en", replace=_no_request) is None


@pytest.mark.parametrize(
    "reply", [None, "She   left!", "She turned\u2028to leave.", "She left,\u0000 then stopped."]
)
def test_bad_protocol_or_whitespace_only_variation_of_existing_prose_is_rejected(reply):
    draft = "Dawn broke. She used a phone. She left."
    assert (
        local_repair(
            draft, spans=[_span(draft, "phone", _ERA)], language="en", replace=lambda _: reply
        )
        is None
    )


def test_duplicate_evidence_with_leading_space_does_not_retarget_following_prose():
    draft = "Silence. Press Save. She ran. Rain fell."
    spans = [_span(draft, " Press Save"), _span(draft, "Save")]
    result = local_repair(draft, spans=spans, language="en", replace=lambda _: "She waited.")
    assert result == "Silence. She ran. Rain fell."


def test_padded_evidence_still_targets_the_original_after_removing_an_earlier_command():
    draft = "Silence. Press Save. She used a phone at dawn. Rain fell."
    spans = [
        _span(draft, " Press Save"),
        _span(draft, "Save"),
        _span(draft, " phone ", _ERA),
        _span(draft, " She used a phone ", _ERA),
    ]

    def edit(prompt):
        data = json.loads(prompt.split("\n", 1)[1])
        assert data["target"] == "She used a phone at dawn."
        for offset, term in data["issues"][_ERA]:
            assert term == term.strip() == data["target"][offset : offset + len(term)]
        return "She lit a lamp at dawn."

    assert local_repair(draft, spans=spans, language="en", replace=edit) == (
        "Silence. She lit a lamp at dawn. Rain fell."
    )


@pytest.mark.parametrize(
    "draft",
    [
        "The boys' boots thudded. 'Stop. Press Save. Wait.'",
        "He said, ‘Look at the boys’ shoes. Press Save. Wait.’",
        "The boys' boots thudded. 'Stop. Press Save. Wait.' The girls' coats were wet.",
    ],
)
def test_possessives_must_not_hide_an_open_quotation(draft):
    assert (
        local_repair(draft, spans=[_span(draft, "Save")], language="en", replace=_no_request)
        is None
    )


@pytest.mark.parametrize("before", ["She couldn't wait.", "‘You can’t wait.’", "'Watch out!'"])
def test_contractions_and_closed_dialogue_still_allow_a_following_instruction(before):
    draft = before + " Press Save."
    assert (
        local_repair(draft, spans=[_span(draft, "Save")], language="en", replace=_no_request)
        == before
    )

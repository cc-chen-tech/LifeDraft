"""Attribute names and titles to people, not adjacent objects or clauses."""

import pytest

from src.game.continuity_ledger import ContinuityLedger

pytestmark = pytest.mark.unit


def _check(story: str, owner: str = "顾长明"):
    ledger = ContinuityLedger.from_state(
        {
            "player_name": "陈澄",
            "character_settings": {
                "relationships": {"key_people": [{"name": owner, "role": "师傅"}]},
            },
        }
    )
    return ledger.validate_story(story, date_info={}, week=0, round_number=0)


@pytest.mark.parametrize(
    "story",
    [
        "“顾师傅，那些老钟，还走吗？”",
        "陈澄望着师傅那铺子，门没锁。",
        "他把师傅那表和旧信放在一起。",
        "师傅：那表，留给你。",
        "“师傅，陈澄拿的是旧表。”",
        "师傅顾长明又说，明天再来。",
        "师傅叫他过来。",
        "师傅叫陈澄进屋。",
        "师傅叫陈澄拿出怀表。",
        "师傅叫陈澄来。",
        "修表师傅顾先生说，下周再来。",
        "顾师傅叫住了他。",
        "师傅顾长明，父亲留下的表还能修好吗？",
        "说到顾长明，父亲放下了钥匙。",
        "碰见顾长明，陈澄想起了父亲。",
        "顾长明是父亲的故交。",
        "顾长明不是陈澄的父亲。",
        "顾长明是父亲请来的师傅。",
        "顾长明是不是陈澄的父亲？",
        "“顾长明，我是陈澄的父亲。”",
        "顾长明是陈澄的师傅，父亲却从不提起他。",
    ],
)
def test_vocative_object_and_nearby_relative_do_not_reassign_roles(story):
    assert _check(story).passed


@pytest.mark.parametrize(
    ("story", "name"),
    [
        ("修表师傅苏敏走进铺子。", "苏敏"),
        ("陈澄的师傅名叫周明远。", "周明远"),
        ("师傅，名叫那英。", "那英"),
        ("师傅叫周明。", "周明"),
        ("师傅叫他过来。他的师傅名叫司马昭。", "司马昭"),
        ("师傅那英说，明天再来。", "那英"),
        ("师傅：王海。", "王海"),
        ("修表师傅李先生说，明天来取。", "李先生"),
        ("师傅欧阳明远与陈澄核对单据。", "欧阳明远"),
        ("师傅上官明说，明天再来。", "上官明"),
        ("师傅诸葛文清递给陈澄一枚零件。", "诸葛文清"),
        ("“顾师傅，那表，留给你。”陈澄的师傅叫何明。", "何明"),
    ],
)
def test_genuine_role_transfers_still_rejected(story, name):
    result = _check(story)
    assert not result.passed
    assert [(issue.code, issue.subject, issue.observed) for issue in result.issues] == [
        ("canonical_name_conflict", "顾长明", name),
    ]


@pytest.mark.parametrize(
    "story",
    [
        "顾长明是陈澄的父亲。",
        "顾长明，陈澄的父亲，收起了表。",
        "陈澄的父亲顾长明在门外等他。",
        "顾长明作为市医院的医生走进了病房。",
        "顾长明，父亲放下了钥匙。顾长明是医生。",
    ],
)
def test_explicit_identity_change_still_rejected(story):
    result = _check(story)
    assert not result.passed
    assert any(issue.code == "identity_role_conflict" for issue in result.issues)


def test_canonical_compound_surname_and_title_are_preserved():
    assert _check("师傅欧阳明远说，明天再来。欧阳师傅，那铺子，还开着吗？", "欧阳明远").passed


def test_conjunction_inside_owner_name_is_not_a_name_boundary():
    assert _check("师傅顾长和说，明天再来。", "顾长和").passed

"""Legacy saves and stale pending introductions must preserve cast identity."""

from copy import deepcopy

import pytest

from src.game.round.character_introduction import CharacterIntroductionService
from src.game.state import PlayerState

pytestmark = [pytest.mark.unit]


def _entry(name):
    return {"character_data": {"name": name, "role": "邻居", "affinity": 43}}


@pytest.mark.parametrize(
    "relationships",
    [
        [{"name": "顾长明", "role": "师傅", "history": ["旧事"]}],
        None,
        {"key_people": None, "notes": "保留"},
        {"key_people": [{"name": "顾长明", "role": "师傅"}], "notes": "保留"},
    ],
)
def test_introduction_preserves_legacy_people_metadata_and_queue(relationships):
    original = deepcopy(relationships)
    other = _entry("周芸")
    state = PlayerState(
        character_settings={"era": {"year": 1996}},
        relationships={"顾长明": 88},
        pending_character_introductions=[_entry("沈明堂"), other],
    )
    # Settings may also reach the service after the state was constructed.
    state.character_settings["relationships"] = relationships
    service = CharacterIntroductionService(lambda: state, None)
    new_person = service.introduce_pending_character(state.pending_character_introductions[0])

    assert new_person == _entry("沈明堂")["character_data"]
    assert relationships == original
    canonical = original if isinstance(original, dict) else {"key_people": original}
    assert state.character_settings == {
        "relationships": {
            **canonical,
            "key_people": [*(canonical["key_people"] or []), new_person],
        },
        "era": {"year": 1996},
    }
    assert state.relationships == {"顾长明": 88, "沈明堂": 43}
    assert state.pending_character_introductions == [other]


@pytest.mark.parametrize(
    "state_fields",
    [
        {"player_name": "顾长明"},
        {"character_settings": {"family": {"family_members": [{"name": "顾长明"}]}}},
        {"character_settings": {"relationships": [{"name": "顾长明", "role": "师傅"}]}},
        {"character_settings": {"relationships": {"key_people": [{"name": "顾长明"}]}}},
        {"characters": {"顾长明": {"role": "师傅"}}},
        {"relationships": {"顾长明": 87}},
    ],
)
def test_stale_duplicate_does_not_recast_or_reset_affinity(state_fields):
    other = _entry("周芸")
    state = PlayerState(
        pending_character_introductions=[_entry("顾长明"), other, _entry(" 顾长明 ")],
        **state_fields,
    )
    expected = state.model_dump()
    expected["pending_character_introductions"] = [other]
    service = CharacterIntroductionService(lambda: state, None)

    assert service.introduce_pending_character(state.pending_character_introductions[0]) is None
    assert state.model_dump() == expected


@pytest.mark.parametrize("name", [" 顾长明 ", "周芸", "沈明堂", "陈澄"])
def test_generation_cannot_enqueue_existing_name(name):
    class Creator:
        def generate_single_relationship_person(self, **kwargs):
            return _entry(name)["character_data"]

    state = PlayerState(
        player_name="陈澄",
        character_settings={
            "relationships": [{"name": "顾长明", "role": "师傅"}],
            "family": {"family_members": [{"name": "周芸"}]},
        },
        pending_character_introductions=[_entry("沈明堂")],
    )
    before = state.model_dump()
    service = CharacterIntroductionService(lambda: state, Creator())
    assert service.maybe_generate_new_character(probability=1.0) is None
    assert state.model_dump() == before


@pytest.mark.parametrize("relationships", [{"key_people": {"旧角色": "顾长明"}}, "顾长明"])
def test_unknown_roster_shape_is_not_overwritten(relationships):
    state = PlayerState(
        character_settings={"relationships": relationships},
        pending_character_introductions=[_entry("沈明堂")],
    )
    before = state.model_dump()
    service = CharacterIntroductionService(lambda: state, None)
    assert service.introduce_pending_character(state.pending_character_introductions[0]) is None
    assert state.model_dump() == before


def test_malformed_pending_name_does_not_partially_update_cast():
    state = PlayerState(pending_character_introductions=[_entry(["沈明堂"]), _entry("周芸")])
    before = state.model_dump()
    service = CharacterIntroductionService(lambda: state, None)
    assert service.introduce_pending_character(state.pending_character_introductions[0]) is None
    assert state.model_dump() == before
    assert service.check_introduction_opportunity() == _entry("周芸")


@pytest.mark.parametrize(
    ("affinity", "expected"), [(None, 50), (87.3, 87), (-5, 0), (120, 100), ("86", 86)]
)
def test_pending_affinity_produces_a_reloadable_save(affinity, expected):
    pending = _entry("沈明堂")
    pending["character_data"]["affinity"] = affinity
    state = PlayerState(pending_character_introductions=[pending])
    service = CharacterIntroductionService(lambda: state, None)
    new_person = service.introduce_pending_character(pending)

    assert new_person["affinity"] == expected
    assert state.relationships == {"沈明堂": expected}
    restored = PlayerState.from_dict(state.to_dict())
    restored.initialize_characters_from_settings()
    assert restored.get_character("沈明堂").affinity == expected


def test_generated_affinity_is_normalized_before_queue_priority():
    class Creator:
        def generate_single_relationship_person(self, **kwargs):
            return {"name": "  沈明堂 ", "role": "邻居", "affinity": "75"}

    state = PlayerState()
    service = CharacterIntroductionService(lambda: state, Creator())
    person = service.maybe_generate_new_character(probability=1.0)

    assert person == {"name": "沈明堂", "role": "邻居", "affinity": 75}
    assert state.pending_character_introductions[0]["priority"] == 6
    assert state.relationships == {}
    assert state.character_settings == {}

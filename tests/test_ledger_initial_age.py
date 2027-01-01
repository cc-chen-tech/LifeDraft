"""Recover a missing identity without turning the current age into the opening age."""

from __future__ import annotations

from copy import deepcopy

import pytest

from src.game.continuity_ledger import ContinuityLedger
from src.game.state import PlayerState
from src.game.world_model import WorldModel
from tests.test_generation_prompt_http_contracts import (
    _NAMES,
    _PROSE,
    _event,
    _provider,
    _scheduled,
    _state,
)

pytestmark = pytest.mark.unit


def _age(ledger, name):
    return ledger.immutable_identities[name]["age_baseline"]


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("origin,projection,expected", [
    (None, 28, 28),
    (None, "28", 28),
    (None, "\x1e28\x1e", 28),
    (27, "\x1e28\x1e", 27),
    (0, 28, 0),
    (27, 28, 27),
    (120, 28, 120),
    (False, 28, 28),
    (-1, 28, 28),
    (None, None, 29),
    (None, True, 29),
    (None, 121, 29),
    (None, 26.6, 29),
    (None, "invalid", 29),
])
def test_ledger_seeds_the_opening_age_without_changing_today(language, origin, projection, expected):
    state = _state(language)
    if origin is not None:
        state.character_settings["story_origin"] = {"starting_age": origin}
    state.character_settings["age"] = {"age": projection}
    settings = deepcopy(state.character_settings)
    name = _NAMES[language]
    assert _age(ContinuityLedger.from_state(state.to_dict()), name) == expected
    world = WorldModel.from_player_state(state)
    assert _age(world.continuity_ledger, name) == expected
    assert state.character_settings == settings and state.age == 29
    loaded = PlayerState.from_dict(state.to_dict())
    assert loaded.continuity_ledger["immutable_identities"][name]["age_baseline"] == expected
    # Changing projections or advancing another year never rewrites existing facts.
    loaded.character_settings["age"] = {"age": 21}
    loaded.age = 30
    assert _age(ContinuityLedger.from_player_state(loaded), name) == expected


@pytest.mark.parametrize("tier", ["fast", "expert", "master"])
def test_scheduled_prompt_distinguishes_the_start_from_today_on_a_cold_read(tier, monkeypatch):
    monkeypatch.delenv("E2E_DETERMINISTIC_STORY", raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    state = _state("zh")
    assert state.age == 29 and not state.continuity_ledger["immutable_identities"]
    chunks = []
    with _provider(tier, _event("zh")) as (gen, requests):
        assert _scheduled(gen, state, "zh", chunks) == _PROSE["zh"]
    (post,) = requests
    rendered = "\n".join(m["content"] for m in post["messages"])
    assert "主角当前年龄：29岁" in rendered
    assert "初始年龄28岁" in rendered and "初始年龄29岁" not in rendered
    assert state.age == 29 and chunks == [_PROSE["zh"]]


def test_age_check_still_compares_the_current_age():
    ledger = ContinuityLedger.from_player_state(_state("zh"))
    assert _age(ledger, "林岚") == 28
    for age in (28, 29):
        verdict = ledger.validate_story(
            f"林岚今年{age}岁。", date_info={"age": 29}, week=0, round_number=0,
        )
        assert any(i.code == "age_mismatch" for i in verdict.issues) == (age != 29)

"""An accepted origin change supersedes the draft profile, not a played chapter."""

from __future__ import annotations

from copy import deepcopy

import pytest

from src.database.models import Game, GameState, User
from src.database.state_repository import StateRepository
from src.game.continuity_ledger import ContinuityLedger
from src.game.daily_timeline import build_daily_timeline
from src.game.state import PlayerState
from src.game.story_origin import (
    StoryOriginLocked,
    StoryOriginRevisionConflict,
    project_story_origin,
    rebase_draft_story_origin,
)
from tests.test_generation_prompt_http_contracts import (
    _NAMES,
    _PROSE,
    _event,
    _provider,
    _scheduled,
    _state,
)


def _source(lang):
    state = _state(lang)
    state.timeline = build_daily_timeline(start_date="2026-09-10", day_index=0)
    state.age = 28
    origin = dict(
        revision=1, start_date="2026-09-10", starting_age=28, era_description="当代小城",
        life_stage_description="在书店做事", world_context="书店与钟楼隔河相望",
    )
    settings = project_story_origin(state.character_settings, origin)
    settings.update(
        family={"family_members": [{"name": "林荷", "role": "母亲"}]},
        relationships={"key_people": [{"name": "唐珂", "relationship": "朋友", "role": "画家"}]},
        occupation={"occupation": "装帧师"},
    )
    state.character_settings = settings
    state.continuity_ledger = ContinuityLedger.from_player_state(state).to_dict()
    assert {"林荷", "唐珂", _NAMES[lang]} <= state.continuity_ledger["immutable_identities"].keys()
    return state.to_dict(), dict(origin, starting_age=33)


@pytest.mark.unit
@pytest.mark.parametrize("age", [0, 28, 33, 120])
def test_rebase_refreshes_all_profile_identities_only_on_the_new_copy(age):
    source, candidate = _source("zh")
    source["continuity_ledger"]["corrections"] = [{"code": "earlier_review"}]
    original = deepcopy(source)
    rebased = rebase_draft_story_origin(source, dict(candidate, starting_age=age), expected_revision=1)
    assert source == original
    ledger = rebased["continuity_ledger"]
    assert ledger["corrections"] == original["continuity_ledger"]["corrections"]
    assert set(ledger["immutable_identities"]) == {"林岚"}
    hero = ledger["immutable_identities"]["林岚"]
    assert hero["age_baseline"] == rebased["age"] == age
    assert hero["roles"] == ["装帧师"] and hero["relationships"] == ["主角"]


@pytest.mark.unit
@pytest.mark.parametrize("played", [True, False])
def test_a_locked_or_stale_attempt_does_not_mutate_identity(played):
    source, candidate = _source("zh")
    if played:
        source["current_event_data"] = {"event_description": "在河的另一边。"}
    original = deepcopy(source)
    with pytest.raises(StoryOriginLocked if played else StoryOriginRevisionConflict):
        rebase_draft_story_origin(source, candidate, expected_revision=1 if played else 2)
    assert source == original


@pytest.mark.integration
@pytest.mark.parametrize("lang", ["zh", "en"])
def test_first_scheduled_prompt_reads_only_rebased_profile_identities(db_session, lang, monkeypatch):
    monkeypatch.delenv("E2E_DETERMINISTIC_STORY", raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    source, candidate = _source(lang)
    user = User(private_id="ORIGIN-IDENTITIES", public_id="ORID01")
    db_session.add(user)
    db_session.flush()
    game = Game(user_id=user.user_id, language=lang, initial_state=source)
    db_session.add(game)
    db_session.commit()
    new = PlayerState.from_dict(rebase_draft_story_origin(source, candidate, expected_revision=1))
    StateRepository.save_story_origin_progress_in_session(
        db_session, game.game_id, user.user_id, new, expected_revision=1,
    )
    db_session.expire_all()
    snapshot = db_session.query(GameState).filter_by(game_id=game.game_id).one()
    loaded = PlayerState.from_dict(snapshot.state_json)
    assert game.initial_state["age"] == 28 and loaded.age == 33
    assert loaded.character_settings["story_origin"]["revision"] == 2
    chunks = []
    with _provider("fast", _event(lang)) as (gen, requests):
        assert _scheduled(gen, loaded, lang, chunks) == _PROSE[lang]
    (post,) = requests
    prompt = "\n".join(message["content"] for message in post["messages"])
    assert "林荷" not in prompt and "唐珂" not in prompt
    assert "初始年龄28岁" not in prompt
    if lang == "zh":
        assert "主角当前年龄：33岁" in prompt and "初始年龄33岁" in prompt
    assert loaded.continuity_ledger["immutable_identities"][_NAMES[lang]]["age_baseline"] == 33
    assert chunks == [_PROSE[lang]]


@pytest.mark.unit
@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("previous", ["missing", "empty", "family_only"])
def test_unseeded_hero_waits_for_late_creation_settings(lang, previous):
    source, candidate = _source(lang)
    name = _NAMES[lang]
    if previous == "missing":
        source.pop("continuity_ledger")
    elif previous == "empty":
        source["continuity_ledger"] = ContinuityLedger().to_dict()
    else:
        del source["continuity_ledger"]["immutable_identities"][name]
    updated = rebase_draft_story_origin(source, candidate, expected_revision=1)
    updated["character_settings"]["occupation"]["occupation"] = "木雕师"
    identities = ContinuityLedger.from_state(updated).immutable_identities
    assert set(identities) == {name}
    assert identities[name]["roles"] == ["木雕师"]
    assert identities[name]["age_baseline"] == 33

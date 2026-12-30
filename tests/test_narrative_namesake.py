"""Treat a manual namesake as a hidden card, not a second protagonist."""

from copy import deepcopy

import pytest

from config.prompts.story_prompts import (
    get_event_generation_prompt,
    get_options_only_prompt,
    get_round_event_prompt,
    get_story_only_prompt,
)
from src.api.session_store import session_store
from src.database.singletons import get_game_db
from src.game.game_loop import GameLoop
from src.game.state import CharacterState, PlayerState
from src.mcp.relationship_service import RelationshipMCPService
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import db_engine  # noqa: F401
from tests.test_generation_prompt_http_contracts import _NAMES, _PROSE, _event
from tests.test_initial_cast_refresh import _created
from tests.test_narrative_envelopes import loopback
from tests.test_regeneration_receipts import provider  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings", "provider")]


def _names(language):
    return ("阿晓", "阿晓雨") if language == "zh" else ("Josie", "Josie Ann")


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("daily", [True, False])
async def test_alias_mask_reaches_the_actual_prose_and_options_without_changing_the_saved_card(
    language, daily, monkeypatch,
):
    monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", str(daily))
    name, other = _names(language)
    async with _created(language, []) as (api, game, user, _):
        listing = f"/api/collection/{game}"
        for who in (name, other):
            assert (await api.post(listing + "/characters/create", json={"name": who})).status_code == 200
        response = await api.patch(f"/api/games/{game}/character-settings", json={
            "player_name": name, "character_settings": {"traits": {"role": "叙述者"}},
        })
        assert response.status_code == 200
        saved = get_game_db().load_saved_game(game, user)
        assert name in saved["characters"] and saved["relationships"][name] == 50
        session_store.remove(game, user)
        scene = (" " if language == "en" else "").join([_PROSE[language].replace(_NAMES[language], name)] * 20)
        with loopback(scene, _event(language), quality="fast") as (gen, calls):
            loop = GameLoop(language=language, ai_generator=gen, quality_level="fast")
            try:
                loop.game_id = game
                state = loop.load_game(saved, resume_workers=False)
                state.pending_character_introductions = [{}, {}, {}]
                visible = []
                event = loop.generate_round_event(stream_callback=visible.append)
                assert event.event_description == scene and visible == [scene]
                assert get_game_db().save_game_progress(game, state)
            finally:
                loop.shutdown()
        prose, menu = ["\n".join(m["content"] for m in c["messages"]) for c in calls]
        assert name in prose and other + "(50)" in prose
        assert name + "(50)" not in prose
        offered = [s.split("、") for s in menu.splitlines() if other in s]
        assert any(other in row for row in offered)
        assert all(name not in row for row in offered)
        assert scene in menu
        reread = get_game_db().load_saved_game(game, user)
        for field in ("characters", "relationships"):
            assert reread[field][name] == saved[field][name]


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("route", ["state", "story", "weekly", "previous", "menu", "authored"])
def test_derived_cast_excludes_only_the_current_player_without_erasing_authored_people(language, route):
    name, other = _names(language)
    settings = {"relationships": {"key_people": [{"name": name, "role": "掌柜"}]}} if route == "authored" else {}
    state = PlayerState(player_name=name, character_settings=settings, relationships={name: 53, other: 54})
    state.characters[name] = CharacterState(name=name, affinity=53).model_dump()
    state.characters[other] = CharacterState(name=other, affinity=54).model_dump()
    full = state.to_dict()
    old = deepcopy(full)
    if route in ("state", "authored"):
        prompt = state.to_prompt_context()
        if route == "authored":
            assert prompt["character_settings"]["relationships"]["key_people"] == settings["relationships"]["key_people"]
            authored = get_options_only_prompt(name + "。", full, settings, language)
            assert any(name in line.split("、") for line in authored.splitlines())
        for field in ("characters", "relationships"):
            assert prompt[field] == {other: old[field][other]}
    elif route == "menu":
        menu = get_options_only_prompt(name + "。", full, settings, language)
        assert any(other in s.split("、") for s in menu.splitlines())
        assert not any(name in s.split("、") for s in menu.splitlines())
    else:
        if route == "story":
            prompt = get_story_only_prompt(full, language)
        elif route == "weekly":
            prompt = get_round_event_prompt(full, language, 1, "")
        else:
            prompt = get_event_generation_prompt(full, language)
        assert name + "(53)" not in prompt and other + "(54)" in prompt
    assert full == old and state.to_dict() == old


@pytest.mark.parametrize("language", ["zh", "en"])
def test_hidden_self_relation_cannot_trigger_a_companion_event(language):
    name, other = _names(language)
    player = PlayerState(player_name=name, character_settings={"gender": {"gender": "male"}})
    for who in (name, other):
        player.characters[who] = CharacterState(
            name=who, gender="female", sexual_orientation="heterosexual", relationship_status="single",
            affinity=85, trust=85,
        ).model_dump()
    saved = deepcopy(player.characters)
    service = RelationshipMCPService(player_gender="male", player_orientation="heterosexual")
    events = service.get_triggered_events(player, max_events=20)
    assert {event["character_name"] for event in events} == {other}
    assert player.characters == saved

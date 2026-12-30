"""Treat a manual namesake as a hidden card, not a second protagonist."""

from copy import deepcopy

import pytest

from config.prompts.story_prompts import (
    get_event_generation_prompt,
    get_options_only_prompt,
    get_round_event_prompt,
    get_story_only_prompt,
    resolve_protagonist_name,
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
        assert _instruction(language, name) in prose
        assert _instruction(language, _NAMES[language]) not in prose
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


def _instruction(language, name):
    if language == "zh":
        return f"主角名称是：{name}。"
    return f"The protagonist's exact name is: {name}."


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("section", [None, "identity", "profile", "basic"])
async def test_explicit_rename_updates_the_saved_hero_fields_only(language, section):
    from src.ai.story_generator import StoryGenerator

    new, _ = _names(language)
    original = _NAMES[language]
    alias = {"player_name": original, "name": original, "notes": original}
    incoming = {section: alias} if section else alias
    incoming["family"] = {"family_members": [{"name": original, "role": "朋友"}]}
    async with _created(language, []) as (api, game, user, live):
        path = f"/api/games/{game}/character-settings"
        assert (await api.patch(path, json={"character_settings": incoming})).status_code == 200
        before = deepcopy(live.character_settings)
        response = await api.patch(path, json={
            "player_name": new, "character_settings": {"traits": {"role": "装帧师"}},
        })
        assert response.status_code == 200
        saved = get_game_db().load_saved_game(game, user)
        settings = saved["character_settings"]
        assert live.player_name == saved["player_name"] == new
        assert live.character_settings == settings
        assert settings["name"] == new
        fields = settings[section] if section else settings
        assert fields["name"] == fields["player_name"] == new
        assert fields["notes"] == original
        assert settings["family"] == before["family"]
        assert resolve_protagonist_name(saved, settings, None) == new
        assert StoryGenerator._extract_player_name(saved) == new
        for prompt in (
            get_story_only_prompt(saved, language=language, character_settings=settings),
            get_round_event_prompt(saved, language, 0, "", character_settings=settings),
        ):
            assert _instruction(language, new) in prompt
            assert _instruction(language, original) not in prompt


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("mode", ["empty", "session", "unchanged"])
async def test_edit_without_a_role_rename_preserves_the_authored_name(language, mode):
    original = _NAMES[language]
    async with _created(language, []) as (api, game, user, _):
        incoming = {"identity": {"name": original}}
        data = {"character_settings": incoming}
        if mode != "empty":
            data["player_name"] = "heartbeat-731" if mode == "session" else original
        response = await api.patch(f"/api/games/{game}/character-settings", json=data)
        assert response.status_code == 200
        saved = get_game_db().load_saved_game(game, user)
        settings = saved["character_settings"]
        assert settings["identity"] == incoming["identity"] and settings["name"] == original
        assert resolve_protagonist_name(saved, settings, None) == original


@pytest.mark.parametrize("language", ["zh", "en"])
def test_non_story_labels_are_not_a_rename_and_explicit_names_still_win(language):
    name, other = _names(language)
    original = _NAMES[language]
    settings = {"identity": {"name": original}}
    for source in ({"player_name": "heartbeat-731"}, {"player_name": ""}, {"name": name}, {}):
        assert resolve_protagonist_name(source, settings, None) == original
    assert resolve_protagonist_name({"player_name": name}, settings, other) == other
    assert resolve_protagonist_name({"player_name": name}, {}, None) == name
    assert resolve_protagonist_name({"name": name}, {}, None) == name


@pytest.mark.parametrize("language", ["zh", "en"])
def test_explicit_role_rename_does_not_rewrite_distinct_names_or_shared_input(language):
    from src.game.profile_name import renamed_profile

    name, other = _names(language)
    original = _NAMES[language]
    settings = {
        "identity": {"name": original, "player_name": other, "details": {"name": original}},
        "basic": {"name": other}, "profile": original, "name": original,
        "relationships": {"key_people": [{"name": original}]},
    }
    before = deepcopy(settings)
    result = renamed_profile(settings, original, name)
    expected = deepcopy(settings)
    expected["name"] = name
    expected["identity"]["name"] = name
    assert result == expected and settings == before
    assert renamed_profile({}, original, name) == {}
    assert renamed_profile(settings, "", name) == before


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("route", ["state", "story", "weekly", "previous", "menu", "events"])
@pytest.mark.parametrize("section", ["identity", "basic", "profile", "name"])
def test_companions_follow_the_prompt_when_an_old_label_survives(language, route, section):
    label, hero = ("阿雪", "林茵") if language == "zh" else ("Alice", "Bob")
    settings = {"name": hero} if section == "name" else {section: {"name": hero}}
    state = PlayerState(
        player_name=label, character_settings=settings, relationships={label: 73, hero: 65},
    )
    for who in (label, hero):
        state.characters[who] = CharacterState(
            name=who, gender="female", sexual_orientation="heterosexual",
            relationship_status="single", affinity=85, trust=85,
        ).model_dump()
    full = state.to_dict()
    original = deepcopy(full)
    if route == "state":
        messages = state.to_prompt_context()
        for field in ("characters", "relationships"):
            assert messages[field] == {label: full[field][label]}
    elif route == "events":
        service = RelationshipMCPService(player_gender="male", player_orientation="heterosexual")
        triggered = service.get_triggered_events(state, max_events=20)
        assert {event["character_name"] for event in triggered} == {label}
    elif route == "menu":
        for source in (full, state.to_prompt_context()):
            prompt = get_options_only_prompt(hero + "。", source, settings, language)
            available = [line.split("、") for line in prompt.splitlines()]
            assert any(label in row for row in available)
            assert not any(hero in row for row in available)
    else:
        for source in (full, state.to_prompt_context()):
            if route == "story":
                prompt = get_story_only_prompt(source, language, character_settings=settings)
            elif route == "weekly":
                prompt = get_round_event_prompt(source, language, 1, "", character_settings=settings)
            else:
                prompt = get_event_generation_prompt(source, language, character_settings=settings)
            assert label + "(73)" in prompt and hero + "(65)" not in prompt
    assert full == state.to_dict() == original


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("explicit", ["Cora", "test-1774", None])
@pytest.mark.parametrize("round_prompt", [False, True])
def test_explicit_story_identity_selects_only_its_own_score(language, explicit, round_prompt):
    data = {"player_name": "Alice", "relationships": {"Alice": 55, "Bob": 62, "Cora": 67}}
    kwargs = dict(character_settings={"identity": {"name": "Bob"}}, player_name=explicit)
    if round_prompt:
        prompt = get_round_event_prompt(data, language, 1, "", **kwargs)
    else:
        prompt = get_story_only_prompt(data, language, **kwargs)
    assert "Alice(55)" in prompt
    assert ("Cora(67)" in prompt) == (explicit != "Cora")
    assert ("Bob(62)" in prompt) == (explicit == "Cora")


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("daily", [True, False])
async def test_loaded_identity_and_manual_label_reach_both_model_requests(language, daily):
    from config.feature_flags import reset_features, set_feature
    from src.database.collection_snapshot import new_game_state
    from src.database.models import SessionLocal

    label, hero = ("阿雪", "林茵") if language == "zh" else ("Alice", "Bob")
    set_feature("daily_timeline_v2", daily)
    try:
        async with _created(language, []) as (api, game, user, _):
            for who in (label, hero):
                path = f"/api/collection/{game}/characters/create"
                assert (await api.post(path, json={"name": who})).status_code == 200
            db = get_game_db()
            raw = db.load_saved_game(game, user)
            raw["player_name"] = label
            raw["character_settings"].setdefault("identity", {})["name"] = hero
            with SessionLocal.begin() as conn:
                conn.add(new_game_state(
                    conn, game_id=game, week=raw["week"], age=raw["age"], state_json=raw,
                ))
            session_store.remove(game, user)
            paragraph = _PROSE[language].replace(_NAMES[language], hero)
            scene = (" " if language == "en" else "").join([paragraph] * 20)
            with loopback(scene, _event(language), quality="fast") as (gen, calls):
                loop = GameLoop(language=language, ai_generator=gen, quality_level="fast")
                try:
                    loop.game_id = game
                    state = loop.load_game(db.load_saved_game(game, user), resume_workers=False)
                    state.pending_character_introductions = [{}, {}, {}]
                    visible = []
                    event = loop.generate_round_event(stream_callback=visible.append)
                    assert visible == [scene] and event.event_description == scene
                    assert db.save_game_progress(game, state)
                finally:
                    loop.shutdown()
            body, menu = ["\n".join(m["content"] for m in req["messages"]) for req in calls]
            assert hero in body and label + "(50)" in body and hero + "(50)" not in body
            assert any(label in s.split("、") for s in menu.splitlines())
            assert all(hero not in s.split("、") for s in menu.splitlines())
            updated = db.load_saved_game(game, user)
            for key in ("player_name", "relationships", "characters"):
                assert updated[key] == raw[key]
    finally:
        reset_features()

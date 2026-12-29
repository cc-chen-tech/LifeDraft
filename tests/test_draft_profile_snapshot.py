"""Late profile PATCH must not carry the previous draft's cast into the prompt."""

from __future__ import annotations

import json
from copy import deepcopy

import pytest

from src.api.session_store import session_store
from src.database.models import Game, SessionLocal, User
from src.database.singletons import get_game_db
from src.game.round.event_generator import RoundEventGenerator
from src.game.state import PlayerState
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import client, db_engine  # noqa: F401
from tests.test_generation_prompt_http_contracts import _CHOICES, _NAMES, _PROSE, _event, _provider
from tests.test_origin_identity_refresh import _source
from tests.test_regeneration_receipts import game_session, provider  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings", "provider")]


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("warm", [True, False])
@pytest.mark.parametrize("change", ["job", "hero", "family", "associate"])
async def test_only_the_latest_preplay_identities_are_replayed(request, language, warm, change):
    source, origin = _source(language)
    old = _NAMES[language]
    name = ("江枫" if language == "zh" else "Rowan") if change == "hero" else old
    patch = {
        "job": {"occupation": {"occupation": "木雕师"}},
        "hero": {"name": name},
        "family": {"family": {"family_members": [{"name": "付萍", "role": "外婆"}]}},
        "associate": {"relationships": {"key_people": [
            {"name": "吴霜", "relationship": "同事", "role": "翻译"},
        ]}},
    }[change]
    old_label, new_label = {
        "job": ("装帧师", "木雕师"), "hero": (old, name),
        "family": ("林荷", "付萍"), "associate": ("唐珂", "吴霜"),
    }[change]
    with game_session(True, current=False, language=language, first_day=True) as (game, user, reload):
        db = get_game_db()
        assert db.save_game_progress(game, PlayerState.from_dict(source))
        live = reload().game_loop
        url = f"/api/games/{game}"
        async with client(user) as api:
            if change in ("hero", "job"):
                rebase = await api.patch(
                    url + "/story-origin", json={"expected_revision": 1, "story_origin": origin},
                )
                assert rebase.status_code == 200
            if not warm:
                session_store.remove(game, user)
            response = await api.patch(
                url + "/character-settings", json={"character_settings": patch, "player_name": name},
            )
            assert response.status_code == 200
        stored = db.load_saved_game(game, user)
        if warm:
            assert live.player_state.continuity_ledger == stored["continuity_ledger"]
        loaded = reload().game_loop.player_state
        assert loaded.player_name == name
        assert loaded.age == (33 if change in ("hero", "job") else 28)
        expected = _PROSE[language].replace(old, name)
        envelope = json.loads(_event(language))
        envelope["event_description"] = expected
        chunks = []
        with _provider("fast", json.dumps(envelope, ensure_ascii=False)) as (gen, requests):
            engine = RoundEventGenerator(lambda: loaded, gen, lambda: language, None, None, None)
            event = engine._generate_scheduled_event(
                [{"description": _CHOICES[language][0], "parties": [name]}],
                loaded, stream_callback=chunks.append,
            )
        (post,) = requests
        prompt = "\n".join(m["content"] for m in post["messages"])
        assert old_label not in prompt and new_label in prompt
        assert event.event_description == expected and chunks == [expected]
        assert not request.getfixturevalue("provider")[0]


@pytest.mark.parametrize("played", [True, False])
async def test_a_played_chapter_or_unrelated_profile_change_keeps_prior_facts(request, played):
    source, _ = _source("zh")
    source["continuity_ledger"]["immutable_identities"]["林岚"]["aliases"] = ["小岚"]
    with game_session(True, current=played, first_day=True) as (game, user, reload):
        db = get_game_db()
        if played:
            source["current_event_data"] = db.load_saved_game(game, user)["current_event_data"]
        assert db.save_game_progress(game, PlayerState.from_dict(source))
        live = reload().game_loop
        original = deepcopy(live.player_state.continuity_ledger)
        patch = {"occupation": {"occupation": "木雕师"}} if played else {"traits": ["镇定"]}
        async with client(user) as api:
            response = await api.patch(
                f"/api/games/{game}/character-settings", json={"character_settings": patch},
            )
            assert response.status_code == 200
        assert db.load_saved_game(game, user)["continuity_ledger"] == original
        assert live.player_state.continuity_ledger == original
        assert not request.getfixturevalue("provider")[0]


@pytest.mark.parametrize("index", ["unknown", {"i": 2}, [1], -1, "0", 0])
@pytest.mark.parametrize("played", [False, True])
async def test_legacy_day_must_confirm_a_draft_before_reseeding(request, index, played):
    source, _ = _source("zh")
    source.update(timeline={"version": 1, "day_index": index}, timeline_version=1)
    if played:
        source["week"] = 1
    with SessionLocal() as tx:
        owner = User(private_id="draft-owner", public_id="draft-reader")
        tx.add(owner)
        tx.flush()
        game = Game(user_id=owner.user_id, language="zh", constraint_level="expert",
                    initial_state=source)
        tx.add(game)
        tx.commit()
        user_id, game_id = owner.user_id, game.game_id
    async with client(user_id) as api:
        response = await api.patch(
            f"/api/games/{game_id}/character-settings",
            json={"character_settings": {"occupation": {"occupation": "木雕师"}}},
        )
        assert response.status_code == 200
    stored = get_game_db().load_saved_game(game_id, user_id)
    assert stored["character_settings"]["occupation"]["occupation"] == "木雕师"
    if not played and index in ("0", 0):
        assert stored["continuity_ledger"]["immutable_identities"]["林岚"]["roles"] == ["木雕师"]
    else:
        assert stored["continuity_ledger"] == source["continuity_ledger"]
    assert not request.getfixturevalue("provider")[0]


@pytest.mark.parametrize("independent", [True, False])
async def test_job_change_preserves_other_recorded_facts(request, independent):
    source, _ = _source("zh")
    hero = source["continuity_ledger"]["immutable_identities"]["林岚"]
    hero.update(aliases=["小岚"], description="住在河南岸", age_baseline=27)
    if independent:
        hero["source"] = {"kind": "legacy"}
    expected = deepcopy(hero)
    if not independent:
        expected["roles"] = ["木雕师"]
    with game_session(True, current=False, first_day=True) as (game, user, reload):
        db = get_game_db()
        assert db.save_game_progress(game, PlayerState.from_dict(source))
        live = reload().game_loop
        async with client(user) as api:
            response = await api.patch(
                f"/api/games/{game}/character-settings",
                json={"character_settings": {"occupation": {"occupation": "木雕师"}}},
            )
            assert response.status_code == 200
        stored = db.load_saved_game(game, user)["continuity_ledger"]
        assert stored["immutable_identities"]["林岚"] == expected
        assert live.player_state.continuity_ledger == stored
        assert not request.getfixturevalue("provider")[0]

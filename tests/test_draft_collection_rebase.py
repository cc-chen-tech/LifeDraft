"""Rebasing a draft retires settings, not independent collection choices."""

from copy import deepcopy

import pytest

from src.api.session_store import session_store
from src.database.singletons import get_game_db
from src.game.state import PlayerState
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import db_engine  # noqa: F401
from tests.test_initial_cast_refresh import _created, _patch
from tests.test_origin_identity_refresh import _source
from tests.test_regeneration_receipts import provider  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings", "provider")]


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("warm", [True, False])
@pytest.mark.parametrize("kind", ["distinct", "collision", "legacy"])
async def test_manual_card_survives_origin_changes_and_cold_reads(request, language, warm, kind):
    name = "江梅" if language == "zh" else "June"
    _, candidate = _source(language)
    async with _created(language) as (api, game, user, live):
        db = get_game_db()
        listing = f"/api/collection/{game}"
        route = f"/api/games/{game}/story-origin"
        assert (await api.post(listing + "/characters/create", json={"name": name})).status_code == 200
        if kind == "collision":
            await _patch(api, game, [{"name": name}, {"name": "唐珂", "role": "画家"}])
        original = db.load_saved_game(game, user)
        if kind == "legacy":
            original.pop("draft_cast_members", None)
            assert db.save_game_progress(game, PlayerState.from_dict(original))
        assert "唐珂" in original["characters"]
        assert name in original["characters"] and name in original["relationships"]
        if not warm:
            session_store.remove(game, user)
        for revision in (1, 2):
            change = {"expected_revision": revision, "story_origin": dict(candidate, starting_age=32 + revision)}
            response = await api.patch(route, json=change)
            assert response.status_code == 200
            saved = db.load_saved_game(game, user)
            assert saved["age"] == 32 + revision
            assert saved["characters"] == {name: original["characters"][name]}
            assert saved["relationships"] == {name: original["relationships"][name]}
            assert "relationships" not in saved["character_settings"]
            assert "唐珂" not in saved["continuity_ledger"]["immutable_identities"]
            current = (await api.get(f"/api/games/{game}")).json()["player_state"]
            assert current["characters"] == saved["characters"]
            assert (await api.patch(route, json=change)).status_code == 409
            assert db.load_saved_game(game, user)["characters"] == current["characters"]
        session_store.remove(game, user)
        people = (await api.get(listing)).json()["characters"]
        assert {p["name"] for p in people} == {name, original["player_name"]}
        assert not request.getfixturevalue("provider")[0]


def test_origin_reset_never_imports_uncertain_legacy_cards_or_unpaired_scores():
    from src.game.story_origin import rebase_draft_story_origin

    source, candidate = _source("zh")
    source.update(characters={"来自旧故事": {"role": "掌柜", "name": "来自旧故事"}},
                  relationships={"来自旧故事": 70, "未知来源": 40})
    original = deepcopy(source)
    result = rebase_draft_story_origin(source, candidate, expected_revision=1)
    assert not result["characters"] and not result["relationships"]
    assert source == original


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("history", [True, False])
async def test_old_world_details_are_not_a_manual_card_after_removing_the_preset(language, history):
    name = "张梅" if language == "zh" else "June"
    _, origin = _source(language)
    origin.update(start_date="1611-03-21", era_description="明末江南", world_context="城门初开")
    person = {"name": name, "role": "店长", "relationship": "旧同事", "occupation": "程序员",
              "age": 38, "affinity": 77, "personality_traits": ["安静"], "relationship_desc": "旧同事"}
    if history:
        person["relationship_history"] = "相逢的回忆"
    else:
        person["interaction_count"] = 2
    async with _created(language, []) as (api, game, user, _):
        await _patch(api, game, [person])
        await _patch(api, game, [])
        db = get_game_db()
        before = db.load_saved_game(game, user)
        assert before["characters"][name]["occupation"] == "程序员"
        assert name not in before["draft_cast_members"]
        updated = await api.patch(
            f"/api/games/{game}/story-origin", json={"expected_revision": 1, "story_origin": origin},
        )
        assert updated.status_code == 200
        after = db.load_saved_game(game, user)
        assert name not in after["characters"] and name not in after["relationships"]
        session_store.remove(game, user)
        listing = await api.get(f"/api/collection/{game}")
        assert listing.status_code == 200
        assert name not in {c["name"] for c in listing.json()["characters"]}


@pytest.mark.parametrize("score", [50, 100, 0])
def test_the_manual_card_and_saved_score_must_agree(score):
    from src.game.state import CharacterState
    from src.game.story_origin import rebase_draft_story_origin

    source, candidate = _source("zh")
    source.update(
        draft_cast_members=[], relationships={"阿墨": score, "外客": score},
        characters={
            "阿墨": CharacterState(name="阿墨", affinity=score).model_dump(),
            "外客": CharacterState(name="外客", affinity=40).model_dump(),
        },
    )
    result = rebase_draft_story_origin(source, candidate, expected_revision=1)
    assert result["relationships"] == {"阿墨": score}
    assert result["characters"] == {"阿墨": source["characters"]["阿墨"]}


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("source", [
    "cast_list", "cast_text", "scores_list", "scores_text", "roster_number", "roster_objects",
    "roster_text", "roster_bool", "affinity_bool", "affinity_float", "nested_float", "invalid_exclusions", "invalid_list",
])
async def test_reset_never_treats_damaged_cast_as_an_independent_collection(language, source):
    from sqlalchemy.orm.attributes import flag_modified

    from src.database.models import GameState, SessionLocal

    name = "顾桥" if language == "zh" else "Juniper"
    _, origin = _source(language)
    async with _created(language, []) as (api, game, user, _):
        result = await api.post(f"/api/collection/{game}/characters/create", json={"name": name})
        assert result.status_code == 200
        with SessionLocal.begin() as tx:
            row = tx.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
            old = deepcopy(row.state_json)
            replacement = {
                "cast_list": {"characters": [{"name": name}]},
                "cast_text": {"characters": name},
                "scores_list": {"relationships": [{"name": name}]},
                "scores_text": {"relationships": name},
                "roster_number": {"draft_cast_members": 1},
                "roster_objects": {"draft_cast_members": [{"name": name}]},
                "roster_text": {"draft_cast_members": name},
                "roster_bool": {"draft_cast_members": [True]},
                "affinity_bool": {"relationships": {name: 1}},
                "affinity_float": {"relationships": {name: 50}},
                "nested_float": {},
                "invalid_exclusions": {"collection_exclusions": ["characters"]},
                "invalid_list": {"collection_exclusions": {"characters": True}},
            }[source]
            old.update(replacement)
            if source.startswith("affinity_"):
                old["characters"][name]["affinity"] = True if source == "affinity_bool" else 50.0
            if source == "nested_float":
                old["characters"][name]["event_triggers"]["deep_friendship"] = 80.0
            row.state_json = old
            flag_modified(row, "state_json")
            state_id = row.state_id
        with SessionLocal() as tx:
            persisted = tx.get(GameState, state_id).state_json
            assert persisted == old
            if source == "nested_float":
                assert type(persisted["characters"][name]["event_triggers"]["deep_friendship"]) is float
            if source.startswith("affinity_"):
                assert type(persisted["characters"][name]["affinity"]) is (bool if source == "affinity_bool" else float)
        session_store.remove(game, user)
        response = await api.patch(
            f"/api/games/{game}/story-origin", json={"expected_revision": 1, "story_origin": origin},
        )
        if source.startswith("invalid_"):
            assert response.status_code == 422
            with SessionLocal() as tx:
                row = tx.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
                assert row.state_json == old
        else:
            assert response.status_code == 200
            current = get_game_db().load_saved_game(game, user)
            assert not current["characters"] and not current["relationships"]


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("same_during_reset", [True, False])
@pytest.mark.parametrize("different_era", [True, False])
async def test_manual_card_reappears_when_the_hero_returns_to_their_original_name(
    language, same_during_reset, different_era, monkeypatch, tmp_path,
):
    from config.settings import settings
    from src.database.models import GameState, Image, SessionLocal
    from tests.test_collection_image_receipts import seed_image

    monkeypatch.setattr(settings, "IMAGE_LOCAL_PATH", tmp_path)
    monkeypatch.setattr(settings, "IMAGE_STORAGE_TYPE", "local")
    name = "小荷" if language == "zh" else "Josie"
    _, origin = _source(language)
    if different_era:
        origin.update(start_date="1611-03-21", era_description="明末江南", world_context="城门初开")
    async with _created(language, []) as (api, game, user, live):
        hero = live.player_name
        listing = f"/api/collection/{game}"
        assert (await api.post(listing + "/characters/create", json={"name": name})).status_code == 200
        image = seed_image(game, "character", name)
        unrelated = seed_image(game, "character", "另一张图")
        with SessionLocal() as tx:
            path = tmp_path / tx.get(Image, image).storage_path
        assert (await api.post(f"/api/games/{game}/save-point")).status_code == 200
        initial = get_game_db().load_saved_game(game, user)
        old = next(p["image_url"] for p in (await api.get(listing)).json()["characters"] if p["name"] == name)
        assert old and (await api.get(old)).status_code == 200

        async def rename(target):
            response = await api.patch(f"/api/games/{game}/character-settings", json={
                "player_name": target, "character_settings": {"traits": {"role": "叙述者"}},
            })
            assert response.status_code == 200

        await rename(name)
        if not same_during_reset:
            await rename(hero)
        response = await api.patch(
            f"/api/games/{game}/story-origin", json={"expected_revision": 1, "story_origin": origin},
        )
        assert response.status_code == 200
        session_store.remove(game, user)
        if same_during_reset:
            assert [p["name"] for p in (await api.get(listing)).json()["characters"]] == [name]
            await rename(hero)
        session_store.remove(game, user)
        current = get_game_db().load_saved_game(game, user)
        assert current["characters"] == initial["characters"]
        assert current["relationships"] == initial["relationships"]
        assert {p["name"] for p in (await api.get(listing)).json()["characters"]} == {hero, name}

        person = next(p for p in (await api.get(listing)).json()["characters"] if p["name"] == name)
        assert person["image_url"] == (None if different_era else old)
        assert (await api.get(old)).status_code == (404 if different_era else 200)
        with SessionLocal() as tx:
            snapshots = tx.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.asc()).all()
            referenced = [
                image in {r["image_id"] for r in (snap.collection_images or {}).get("images", [])}
                for snap in snapshots
            ]
            assert any(referenced) and referenced[-1] == (not different_era)
            assert tx.get(Image, unrelated).is_active
        assert path.exists()

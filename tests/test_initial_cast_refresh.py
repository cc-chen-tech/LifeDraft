"""A pre-play roster change must supersede the mirrors created with the game."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from copy import deepcopy

import pytest

from src.api.session_store import session_store
from src.database.models import SessionLocal, User
from src.database.singletons import get_game_db
from src.game.game_loop import GameLoop
from src.game.state import PlayerState
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import client, db_engine  # noqa: F401
from tests.test_collection_image_receipts import slow_models  # noqa: F401
from tests.test_generation_prompt_http_contracts import _NAMES, _PROSE, _event
from tests.test_narrative_envelopes import loopback
from tests.test_origin_identity_refresh import _source
from tests.test_regeneration_receipts import provider  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings", "provider")]


@asynccontextmanager
async def _created(language, people=None):
    source, _ = _source(language)
    settings = dict(source["character_settings"], narrative_style_id="quiet_realism")
    if people is not None:
        settings["relationships"] = {"key_people": people}
    with SessionLocal() as tx:
        owner = User(private_id="cast-owner", public_id="CAST0001")
        tx.add(owner)
        tx.commit()
        user = owner.user_id
    async with client(user) as api:
        response = await api.post("/api/games", json={
            "character_settings": settings, "language": language,
            "player_name": _NAMES[language], "life_vision": "去河畔书屋。", "constraint_level": "fast",
        })
        assert response.status_code == 201
        game = response.json()["game_id"]
        loop = session_store.get(game, user_id=user).game_loop
        try:
            if people is None:
                assert loop.player_state.relationships["唐珂"] == 50
                assert loop.player_state.characters["唐珂"]["role"] == "画家"
            yield api, game, user, loop.player_state
        finally:
            current = session_store.get(game, user_id=user)
            if current and current.game_loop and current.game_loop is not loop:
                current.game_loop.shutdown()
                current.game_loop.ai_generator.ai_client.require_openai_client().close()
            session_store.remove(game, user)
            loop.shutdown()
            loop.ai_generator.ai_client.require_openai_client().close()


async def _patch(api, game, people):
    response = await api.patch(
        f"/api/games/{game}/character-settings",
        json={"character_settings": {"relationships": {"key_people": people}}},
    )
    assert response.status_code == 200


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("replacement", [None, "吴霜"])
async def test_roster_patch_reaches_ordinary_prose_and_menu(request, language, daily, replacement, monkeypatch):
    monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", str(daily))
    async with _created(language) as (api, game, user, live):
        await _patch(api, game, [{"name": replacement, "role": "译员"}] if replacement else [])
        saved = get_game_db().load_saved_game(game, user)
        assert saved["relationships"] == live.relationships
        assert saved["characters"] == live.characters
        session_store.remove(game, user)
        scene = (" " if language == "en" else "").join([_PROSE[language]] * 20)
        with loopback(scene, _event(language), quality="fast") as (gen, calls):
            loop = GameLoop(language=language, ai_generator=gen, quality_level="fast")
            try:
                loop.game_id = game
                state = loop.load_game(saved, resume_workers=False)
                state.pending_character_introductions = [{}, {}, {}]
                chunks = []
                result = loop.generate_round_event(stream_callback=chunks.append)
                assert result.event_description == scene and chunks == [scene]
                assert get_game_db().save_game_progress(game, state)
            finally:
                loop.shutdown()
        prose, menu = [json.dumps(call["messages"], ensure_ascii=False) for call in calls]
        assert "唐珂" not in prose and "唐珂" not in menu
        assert "draft_cast_members" not in prose and "draft_cast_members" not in menu
        for snapshot in (saved, get_game_db().load_saved_game(game, user)):
            assert "唐珂" not in snapshot["relationships"] and "唐珂" not in snapshot["characters"]
        if replacement:
            assert replacement in prose and replacement in menu
            assert saved["relationships"][replacement] == 50
            assert saved["characters"][replacement]["role"] == "译员"
        assert not request.getfixturevalue("provider")[0]


@pytest.mark.parametrize("kind", ["role", "status", "interaction", "affinity", "played", "collision"])
async def test_only_initializer_values_are_replaced(kind):
    async with _created("zh") as (api, game, user, live):
        saved = get_game_db().load_saved_game(game, user)
        if kind == "status":
            saved["characters"]["唐珂"]["status_notes"] = ["旧友"]
        if kind == "interaction":
            saved["characters"]["唐珂"]["interaction_count"] = 1
        if kind == "affinity":
            saved["relationships"]["唐珂"] = 81
        if kind == "played":
            saved["week"] = 1
        saved["relationships"]["同学"] = 70
        original = deepcopy(saved["characters"])
        assert get_game_db().save_game_progress(game, PlayerState.from_dict(saved))
        session_store.remove(game, user)
        name = "同学" if kind == "collision" else "唐珂"
        member = {"name": name, "role": "译员", "relationship": "朋友"}
        await _patch(api, game, [member] if kind in ("role", "collision") else [])
        stored = get_game_db().load_saved_game(game, user)
        if kind == "role":
            original["唐珂"]["role"] = "译员"
        if kind == "collision":
            del original["唐珂"]
            del saved["relationships"]["唐珂"]
        assert stored["relationships"] == saved["relationships"]
        assert stored["characters"] == original


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("kind", ["simple", "rich", "remove_role", "clear_rich", "all_simple"])
async def test_loaded_people_survive_edits_to_their_siblings(daily, kind, monkeypatch):
    monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", str(daily))
    base = {"name": "唐珂", "relationship": "同事"}
    original = dict(base)
    if kind in ("rich", "clear_rich"):
        original.update(affinity=50, personality_traits=["谨慎"], interaction_count=2,
                        last_interaction_week=0, relationship_history="旧友记得春天")
    elif kind == "remove_role":
        original["role"] = "画家"
    async with _created("zh", [original]) as (api, game, user, live):
        first = deepcopy(live.characters["唐珂"])
        target = [original, {"name": "吴霜", "role": "译员"}]
        if kind == "remove_role":
            target = [base]
        elif kind == "clear_rich":
            target = []
        elif kind == "all_simple":
            target = [base, {"name": "吴霜", "relationship": "朋友"}]
        await _patch(api, game, target)
        url = f"/api/games/{game}"
        warm = (await api.get(url)).json()["player_state"]
        saved = get_game_db().load_saved_game(game, user)
        session_store.remove(game, user)
        cold = (await api.get(url)).json()["player_state"]
        for snapshot in (warm, saved, cold):
            assert snapshot["character_settings"]["relationships"]["key_people"] == target
            assert snapshot["relationships"]["唐珂"] == 50
            if kind == "remove_role":
                assert snapshot["characters"]["唐珂"]["role"] == ""
            else:
                assert snapshot["characters"]["唐珂"] == first
            assert ("吴霜" in snapshot["characters"]) == (len(target) == 2)
        assert warm["characters"] == cold["characters"]


@pytest.mark.parametrize("warm", [True, False])
@pytest.mark.parametrize("language", ["zh", "en"])
async def test_late_generated_card_retains_actual_attributes(warm, language):
    person = dict(name="青禾" if language == "zh" else "June", role="友人", age=47,
                  occupation="木匠", affinity=73, trust=82, personality_traits=["谨慎"])
    async with _created(language, []) as (api, game, user, live):
        if not warm:
            session_store.remove(game, user)
        await _patch(api, game, [person])
        url = f"/api/games/{game}"
        initial = (await api.get(url)).json()["player_state"]
        session_store.remove(game, user)
        next_read = (await api.get(url)).json()["player_state"]
        for snapshot in (initial, next_read):
            card = snapshot["characters"][person["name"]]
            assert all(card[key] == value for key, value in person.items())
            assert snapshot["relationships"][person["name"]] == 73


async def test_remove_simple_member_from_mixed_creation_then_clear_replacement():
    people = [{"name": "唐珂", "relationship": "朋友"}, {"name": "田青", "role": "老师"}]
    async with _created("zh", people) as (api, game, user, live):
        await _patch(api, game, [people[1], {"name": "许莉", "relationship": "同事"}])
        assert live.relationships == {"田青": 50, "许莉": 50}
        assert set(live.characters) == {"田青", "许莉"}
        await _patch(api, game, [])
        assert not live.relationships and not live.characters


@pytest.mark.parametrize("description", ["", "同事"])
async def test_editing_the_relationship_and_role_refreshes_both(description):
    async with _created("zh") as (api, game, user, live):
        person = {"name": "唐珂", "role": "译员"}
        if description:
            person["relationship"] = description
        await _patch(api, game, [person])
        saved = get_game_db().load_saved_game(game, user)
        assert saved["characters"] == live.characters
        assert live.characters["唐珂"]["relationship_desc"] == description
        assert live.characters["唐珂"]["role"] == "译员"


@pytest.mark.parametrize("partial", [False, True])
async def test_simple_late_card_keeps_its_relationship_description(partial):
    person = {"name": "江梅", "role": "裁缝", "relationship": "是主角的表姐"}
    if partial:
        person.update(age=41, affinity=65, trust=70)
    async with _created("zh", []) as (api, game, user, live):
        await _patch(api, game, [person])
        session_store.remove(game, user)
        cold = (await api.get(f"/api/games/{game}")).json()["player_state"]
        assert cold["characters"]["江梅"]["relationship_desc"] == person["relationship"]


async def test_empty_table_loaded_with_neutral_override_can_drop_a_removed_member():
    initial = {"name": "唐珂", "personality_traits": ["谨慎"], "affinity": 73}
    sibling = {"name": "吴霜", "role": "译员"}
    async with _created("zh", [initial]) as (api, game, user, live):
        assert live.characters["唐珂"]["affinity"] == live.relationships["唐珂"] == 50
        await _patch(api, game, [initial, sibling])
        assert live.characters["唐珂"]["affinity"] == live.relationships["唐珂"] == 50
        await _patch(api, game, [sibling])
        assert live.relationships == {"吴霜": 50}
        assert set(live.characters) == {"吴霜"}


async def test_neutral_scores_do_not_erase_a_complete_replacement():
    async with _created("zh") as (api, game, user, live):
        person = dict(name="唐珂", role="译员", age=37, personality_traits=[],
                      trust=71, affinity=50, occupation="书店合伙人")
        await _patch(api, game, [person])
        saved = get_game_db().load_saved_game(game, user)
        assert live.characters == saved["characters"]
        assert all(live.characters["唐珂"][key] == value for key, value in person.items())


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("details", ["empty", "name", "complete"])
async def test_remove_from_a_draft_never_deletes_a_same_name_manual_card(language, details):
    name = "江梅" if language == "zh" else "June"
    member = {"name": name}
    if details == "empty":
        member.update(role="", relationship="")
    elif details == "complete":
        member.update(role="裁缝", relationship="朋友")
    async with _created(language, []) as (api, game, user, _):
        url = f"/api/collection/{game}"
        result = await api.post(url + "/characters/create", json={"name": name})
        assert result.status_code == 200
        saved = get_game_db().load_saved_game(game, user)
        await _patch(api, game, [member])
        session_store.remove(game, user)
        await _patch(api, game, [])
        current = get_game_db().load_saved_game(game, user)
        assert current["character_settings"]["relationships"]["key_people"] == []
        assert current["characters"] == saved["characters"]
        assert current["relationships"] == saved["relationships"]
        assert name in [item["name"] for item in (await api.get(url)).json()["characters"]]


@pytest.mark.parametrize("first", [True, False])
async def test_only_profile_owned_names_are_replaceable_after_save(first):
    person = {"name": "江梅"}
    async with _created("zh", [person] if first else []) as (api, game, user, live):
        if not first:
            await _patch(api, game, [person])
        db = get_game_db()
        assert db.save_game_progress(game, live)
        saved = db.load_saved_game(game, user)
        assert saved["draft_cast_members"] == ["江梅"]
        assert "draft_cast_members" not in live.to_prompt_context()
        played = live.model_copy(deep=True)
        played.current_event_data = {"event_description": "林岚走进书店。"}
        assert "draft_cast_members" not in played.to_dict()
        session_store.remove(game, user)
        await _patch(api, game, [])
        current = db.load_saved_game(game, user)
        assert not current["relationships"] and not current["characters"]


@pytest.mark.parametrize("manual", [True, False])
async def test_legacy_removal_requires_the_original_creation_record(manual):
    async with _created("zh", [] if manual else None) as (api, game, user, live):
        db = get_game_db()
        if manual:
            response = await api.post(f"/api/collection/{game}/characters/create", json={"name": "江梅"})
            assert response.status_code == 200
        saved = db.load_saved_game(game, user)
        saved.pop("draft_cast_members", None)
        if manual:
            saved["character_settings"]["relationships"] = {"key_people": [{"name": "江梅"}]}
        assert db.save_game_progress(game, PlayerState.from_dict(saved))
        session_store.remove(game, user)
        await _patch(api, game, [])
        state = db.load_saved_game(game, user)
        assert state["characters"] == (saved["characters"] if manual else {})
        assert state["relationships"] == (saved["relationships"] if manual else {})


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("key", ["npc_name", "npc_1", None])
@pytest.mark.parametrize("manual", [False, True])
async def test_readding_a_namesake_cannot_reuse_the_removed_cast_image(
    language, key, manual, tmp_path, monkeypatch,
):
    from uuid import uuid4

    from config.settings import settings
    from src.database.models import CollectionImageJob, GameState, Image
    from tests.test_collection_image_receipts import seed_image

    monkeypatch.setattr(settings, "IMAGE_LOCAL_PATH", tmp_path)
    monkeypatch.setattr(settings, "IMAGE_STORAGE_TYPE", "local")
    name = "沈明" if language == "zh" else "Juniper"
    async with _created(language, [{"name": name, "role": "店长"}]) as (api, game, user, _):
        base = f"/api/collection/{game}"
        image = seed_image(game, "character", name)
        item = seed_image(game, "item", name)
        main = seed_image(game, "character", name)
        candidate = seed_image(game, "character", name)
        job, other = uuid4().hex, uuid4().hex
        with SessionLocal.begin() as tx:
            tx.get(Image, image).entity_key = f"npc_{name}" if key == "npc_name" else key
            old_path = tmp_path / tx.get(Image, image).storage_path
            tx.get(Image, main).entity_key = "player_main"
            tx.get(Image, candidate).metadata_json = {"batch_id": uuid4().hex}
            for operation, kind in [(job, "character"), (other, "item")]:
                tx.add(CollectionImageJob(
                    job_id=operation, game_id=game, user_id=user, entity_type=kind, name=name,
                    active_key=operation, request_digest=operation, status="running", redraw=True,
                ))

        async def portrait():
            response = await api.get(base)
            assert response.status_code == 200
            return next(p for p in response.json()["characters"] if p["name"] == name)

        old_url = (await portrait())["image_url"]
        original = old_path.read_bytes()
        assert original and (await api.get(old_url)).content == original
        await _patch(api, game, [])
        with SessionLocal() as tx:
            assert tx.get(CollectionImageJob, job).status == "cancelled"
            assert tx.get(CollectionImageJob, job).active_key is None
            assert tx.get(CollectionImageJob, other).status == "running"
            assert not tx.get(Image, image).is_active
            assert all(tx.get(Image, i).is_active for i in (main, candidate, item))
        # A reload, change of era and re-use of the name must not rebind the old image.
        session_store.remove(game, user)
        _, origin = _source(language)
        origin.update(start_date="1611-03-21", era_description="明末江南", world_context="城门初开")
        response = await api.patch(
            f"/api/games/{game}/story-origin", json={"expected_revision": 1, "story_origin": origin},
        )
        assert response.status_code == 200
        if manual:
            assert (await api.post(base + "/characters/create", json={"name": name})).status_code == 200
        else:
            await _patch(api, game, [{"name": name, "role": "诗人"}])
        assert not (await portrait())["image_generated"]
        assert (await api.get(old_url)).status_code == 404
        assert old_path.read_bytes() == original
        with SessionLocal() as tx:
            version = tx.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
            assert image not in {i["image_id"] for i in (version.collection_images or {}).get("images", [])}


@pytest.mark.parametrize("order", ["together", "family_last", "roster_last", "keep_family", "family_only"])
@pytest.mark.parametrize("language", ["zh", "en"])
async def test_release_only_the_last_draft_reference_to_a_cast_member(
    order, language, monkeypatch, tmp_path,
):
    from config.settings import settings
    from src.database.models import Image
    from tests.test_collection_image_receipts import seed_image

    monkeypatch.setattr(settings, "IMAGE_LOCAL_PATH", tmp_path)
    monkeypatch.setattr(settings, "IMAGE_STORAGE_TYPE", "local")
    name = "时明" if language == "zh" else "Morgan"
    people = [] if order == "family_only" else [{"name": name, "role": "同事"}]
    async with _created(language, people) as (api, game, user, _):
        async def update(**fields):
            response = await api.patch(
                f"/api/games/{game}/character-settings", json={"character_settings": fields},
            )
            assert response.status_code == 200

        async def visible_image():
            response = await api.get(f"/api/collection/{game}")
            assert response.status_code == 200
            person = next(c for c in response.json()["characters"] if c["name"] == name)
            return person["image_url"]

        await update(family={"family_members": [{"name": name, "role": "妹妹"}]})
        image = seed_image(game, "character", name)
        old = await visible_image()
        assert (await api.get(old)).status_code == 200
        if order == "together":
            await update(relationships={"key_people": []}, family={"family_members": []})
        elif order == "roster_last":
            await update(family={"family_members": []})
            assert (await visible_image()) == old
            await _patch(api, game, [])
        else:
            if order != "family_only":
                await _patch(api, game, [])
                assert (await visible_image()) == old
            if order != "keep_family":
                await update(family={"family_members": []})
        keep = order == "keep_family"
        with SessionLocal() as tx:
            assert tx.get(Image, image).is_active == keep
        session_store.remove(game, user)
        await _patch(api, game, [{"name": name, "role": "画家"}])
        assert bool(await visible_image()) == keep
        assert (await api.get(old)).status_code == (200 if keep else 404)


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("remove", ["never", "before", "during", "later"])
async def test_hero_alias_only_masks_the_npc_until_their_last_source_is_removed(
    language, remove, monkeypatch, tmp_path,
):
    from config.settings import settings
    from src.database.models import Image
    from tests.test_collection_image_receipts import seed_image

    monkeypatch.setattr(settings, "IMAGE_LOCAL_PATH", tmp_path)
    monkeypatch.setattr(settings, "IMAGE_STORAGE_TYPE", "local")
    name = "时明" if language == "zh" else "Morgan"
    async with _created(language, [{"name": name, "role": "同事"}]) as (api, game, user, live):
        hero = live.player_name
        # The unkeyed row did not win the old NPC card. A name match alone
        # is insufficient to retire it while the player carries this name.
        legacy = seed_image(game, "character", name)
        image = seed_image(game, "character", name)
        with SessionLocal.begin() as tx:
            tx.get(Image, legacy).entity_key = None
            tx.get(Image, image).version = 2

        async def rename(target, clear=False):
            patch = {"relationships": {"key_people": []}} if clear else {"traits": {"role": "叙述者"}}
            response = await api.patch(
                f"/api/games/{game}/character-settings",
                json={"player_name": target, "character_settings": patch},
            )
            assert response.status_code == 200

        await rename(name, remove == "before")
        with SessionLocal() as tx:
            assert tx.get(Image, image).is_active == (remove != "before")
            assert tx.get(Image, legacy).is_active
        if remove == "during":
            await _patch(api, game, [])
        await rename(hero)
        if remove == "later":
            await _patch(api, game, [])
        with SessionLocal() as tx:
            assert tx.get(Image, image).is_active == (remove == "never")
            if remove in ("before", "during"):
                assert tx.get(Image, legacy).is_active
        if remove == "never":
            session_store.remove(game, user)
            response = await api.get(f"/api/collection/{game}")
            assert response.status_code == 200
            assert next(c for c in response.json()["characters"] if c["name"] == name)["image_generated"]


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("save", [None, "save", "save-point"])
@pytest.mark.parametrize("key", [None, "", "generic", "primary"])
@pytest.mark.parametrize("remove", ["before", "during", "never"])
async def test_legacy_portrait_does_not_move_from_a_companion_to_the_hero_or_a_new_era(
    language, save, key, remove, monkeypatch, tmp_path,
):
    from config.settings import settings
    from src.database.models import GameState, Image
    from tests.test_collection_image_receipts import seed_image

    monkeypatch.setattr(settings, "IMAGE_LOCAL_PATH", tmp_path)
    monkeypatch.setattr(settings, "IMAGE_STORAGE_TYPE", "local")
    name = "闻舟" if language == "zh" else "Morgan"
    async with _created(language, [{"name": name, "role": "掌柜"}]) as (api, game, user, live):
        hero = live.player_name
        image = seed_image(game, "character", name)
        with SessionLocal.begin() as tx:
            row = tx.get(Image, image)
            row.entity_key = f"character_{name}" if key == "generic" else None if key == "primary" else key
            row.is_primary = key == "primary"
            original = tmp_path / row.storage_path

        def manifest():
            with SessionLocal() as tx:
                newest = tx.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
                return (newest.collection_images or {}).get("images", [])

        async def url():
            result = await api.get(f"/api/collection/{game}")
            assert result.status_code == 200
            return next((c["image_url"] for c in result.json()["characters"] if c["name"] == name), None)

        async def rename(target, drop=False):
            patch = {"relationships": {"key_people": []}} if drop else {"traits": {"role": "叙述者"}}
            response = await api.patch(
                f"/api/games/{game}/character-settings",
                json={"player_name": target, "character_settings": patch},
            )
            assert response.status_code == 200

        old = await url()
        assert old and (await api.get(old)).content == original.read_bytes()
        if save:
            assert (await api.post(f"/api/games/{game}/{save}")).status_code == 200
            assert any(r["image_id"] == image and r["kind"] == "character" for r in manifest())
        await rename(name, drop=remove == "before")
        mid = await url()
        player_refs = manifest()
        session_store.remove(game, user)
        if remove == "during":
            await _patch(api, game, [])
        await rename(hero)
        assert (await url() == old) == (remove == "never")
        if remove != "never":
            _, origin = _source(language)
            origin.update(start_date="1611-03-21", era_description="明末江南", world_context="城门初开")
            response = await api.patch(
                f"/api/games/{game}/story-origin", json={"expected_revision": 1, "story_origin": origin},
            )
            assert response.status_code == 200
            await _patch(api, game, [{"name": name, "role": "诗人"}])
            session_store.remove(game, user)
            assert not await url()
            assert (await api.get(old)).status_code == 404
            assert image not in {r["image_id"] for r in manifest()}
        else:
            assert (await api.get(old)).content == original.read_bytes()
            assert any(r["image_id"] == image and r["kind"] == "character" for r in manifest())
        assert original.exists()
        assert mid != old
        assert image not in {r["image_id"] for r in player_refs}


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("key", ["", None, "generic", "primary"])
async def test_unkeyed_hero_portrait_cannot_be_reassigned_to_a_companion(
    language, key, monkeypatch, tmp_path,
):
    from config.settings import settings
    from src.database.models import Image
    from tests.test_collection_image_receipts import seed_image

    monkeypatch.setattr(settings, "IMAGE_LOCAL_PATH", tmp_path)
    monkeypatch.setattr(settings, "IMAGE_STORAGE_TYPE", "local")
    name = "闻舟" if language == "zh" else "Morgan"
    async with _created(language, [{"name": name}]) as (api, game, user, live):
        hero = live.player_name

        async def rename(target):
            response = await api.patch(
                f"/api/games/{game}/character-settings",
                json={"player_name": target, "character_settings": {"traits": {"role": "叙述者"}}},
            )
            assert response.status_code == 200
            session_store.remove(game, user)
            result = await api.get(f"/api/collection/{game}")
            assert result.status_code == 200
            return next((c["image_url"] for c in result.json()["characters"] if c["name"] == name), None)

        await rename(name)
        image = seed_image(game, "character", name)
        with SessionLocal.begin() as tx:
            row = tx.get(Image, image)
            row.entity_key = f"character_{name}" if key == "generic" else None if key == "primary" else key
            row.is_primary = key == "primary"
        old = await rename(name)
        assert old and (await api.get(old)).status_code == 200
        assert await rename(hero) != old
        assert await rename(name) == old
        await _patch(api, game, [])
        with SessionLocal() as tx:
            assert tx.get(Image, image).is_active


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("mode", ["two", "redraw", "explicit", "one"])
@pytest.mark.parametrize("remove", [True, False])
async def test_only_the_right_person_can_reuse_a_previously_saved_picture(language, mode, remove, request):
    import asyncio
    import base64

    from config.settings import settings
    from src.database.models import GameState, Image
    from src.services.image_service import shutdown_image_thread_pool
    from tests.test_collection_image_receipts import _IMAGE_REQUESTS, headers, result, seed_image

    # The real redraw worker uses its own connections to the same file DB.
    started, release, expired = request.getfixturevalue("slow_models")
    release.set()
    name = "砚秋" if language == "zh" else "Sage"
    async with _created(language, [{"name": name, "role": "掌柜"}]) as (api, game, user, live):
        base = f"/api/collection/{game}"
        hero = live.player_name

        async def url():
            response = await api.get(base)
            assert response.status_code == 200
            return next((c["image_url"] for c in response.json()["characters"] if c["name"] == name), None)

        async def save(image, kind):
            response = await api.post(f"/api/games/{game}/save-point")
            assert response.status_code == 200
            with SessionLocal() as tx:
                latest = tx.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
                entries = (latest.collection_images or {}).get("images", [])
                assert [(r["image_id"], r["kind"]) for r in entries if r["name"] == name] == (
                    [(image, kind)] if image else []
                )

        async def rename(target):
            response = await api.patch(f"/api/games/{game}/character-settings", json={
                "player_name": target, "character_settings": {"traits": {"role": "叙述者"}},
            })
            assert response.status_code == 200
            session_store.remove(game, user)

        original = seed_image(game, "character", name)
        with SessionLocal.begin() as tx:
            row = tx.get(Image, original)
            row.entity_key = None
            path = settings.IMAGE_LOCAL_PATH / row.storage_path
        first = await url()
        assert first and (await api.get(first)).content == path.read_bytes()
        await save(original, "character")
        latest = original
        if mode == "redraw":
            calls = request.node.stash[_IMAGE_REQUESTS]
            calls["expected"] = base64.b64encode(path.read_bytes()).decode("ascii")
            answer = await api.post(
                f"{base}/characters/{name}/regenerate-image", headers=headers(), json={"feedback": "浅绿色"},
            )
            assert answer.status_code == 202
            await asyncio.to_thread(shutdown_image_thread_pool)
            reply = await result(api, base, answer.json()["data"]["job_id"])
            assert started.is_set() and not expired.is_set() and reply["status"] == "succeeded"
            assert calls["matches"] == [True]
            latest = reply["image_id"]
        elif mode in ("two", "explicit"):
            latest = seed_image(game, "character", name)
            if mode == "two":
                with SessionLocal.begin() as tx:
                    tx.get(Image, latest).entity_key = ""
        previous = await url()
        assert previous and (previous == first) == (mode == "one")
        await save(latest, "character")
        await rename(name)
        assert not await url()
        await save(None, "player")
        if remove:
            await _patch(api, game, [])
            assert not await url()
        await rename(hero)
        if remove:
            await _patch(api, game, [{"name": name, "role": "裁缝"}])
        assert await url() == (None if remove else previous)
        await save(None if remove else latest, "character")
        assert path.exists()
        if remove:
            assert (await api.get(first)).status_code == 404
            assert (await api.get(previous)).status_code == 404

"""Real SQL snapshots distinguish unknown media, explicit absence and exact assets."""

from datetime import datetime
from uuid import uuid4

import pytest

from scripts.model_smoke import _create_owned_fixture
from src.database.models import GameState, Image, PortraitSelection, SessionLocal
from src.database.save_point_repository import SavePointRepository
from src.database.state_repository import StateRepository
from src.game.state import PlayerState
from src.services.image.ownership import StoredImage

pytestmark = pytest.mark.integration


def test_reader_distinguishes_unrecorded_and_empty_and_rejects_ambiguous_identity():
    from src.database.collection_snapshot import CollectionImageRef, read_collection_images

    ref = {"kind": "item", "name": " 木盒 ", "image_id": 37, "fingerprint": "a" * 64}
    raw = {"version": 1, "images": [ref]}
    assert read_collection_images(None) is None
    assert read_collection_images({"version": 1, "images": []}) == ()
    assert read_collection_images(raw) == (CollectionImageRef(**ref),)
    last = {**ref, "image_id": 2**63 - 1}
    assert read_collection_images({**raw, "images": [last]}) == (CollectionImageRef(**last),)
    for corrupt in (
        [], {}, {**raw, "version": True}, {**raw, "version": 2}, {**raw, "images": [ref, ref]},
        {**raw, "images": [ref, {**ref, "name": "另一张卡"}]},
        *({**raw, "images": [{**ref, field: value}]} for field, value in [
            ("image_id", True), ("image_id", 0), ("name", None), ("kind", "location"),
            ("fingerprint", "invalid"),
        ]),
    ):
        assert read_collection_images(corrupt) is None


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("corruption", ["large", "huge", "duplicate-list", "duplicate-field"])
def test_unreadable_references_do_not_clear_a_card_or_block_the_story(language, corruption):
    import json

    user, game = _create_owned_fixture(language=language)
    state = PlayerState(player_name="Lin", age=29)
    saves = SavePointRepository()
    point = saves.create_save_point(game, user, state, "QA")
    assert point
    image = {"kind": "item", "name": "box", "image_id": 4, "fingerprint": "a" * 64}
    if corruption in ("large", "huge"):
        image["image_id"] = 2**63 if corruption == "large" else 10**34
    encoded = json.dumps({"version": 1, "images": [image]})
    if corruption == "duplicate-list":
        encoded = encoded[:-1] + ', "images":[]}'
    if corruption == "duplicate-field":
        encoded = encoded.replace('"image_id": 4', '"image_id": 7, "image_id": 4')
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql(
            "UPDATE game_states SET collection_images=? WHERE state_id=?", (encoded, point)
        )
    source, story = saves.select_save_point(point, user)
    assert story["player_name"] == "Lin" and story["age"] == 29
    assert source.images is None
    assert not source.knows_collection_card("item", "box")


def latest(game):
    with SessionLocal() as db:
        row = db.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
        return row.collection_images


def asset(game, kind, name, key=None, **flags):
    with SessionLocal.begin() as db:
        item = Image(
            game_id=game, image_type=kind, entity_name=name, entity_key=key,
            storage_path=f"{uuid4().hex}.png", prompt_text="synthetic",
            created_at=datetime(2026, 1, 1), **flags,
        )
        db.add(item)
        db.flush()
        return StoredImage.capture(item)


def test_save_state_and_manual_point_capture_only_the_visible_card_and_not_imported_references():
    user, game = _create_owned_fixture(language="zh")
    state = PlayerState.from_dict({
        "player_name": "陆明",
        "characters": {"友人": {"name": "错名"}, "陆明": {"name": "主角的同名条目"}},
        "items": {" 木盒 ": {"image_url": "/untrusted", "image_generated": True}},
        "landmarks": {"古桥": {}, "旧塔": {}},
        "character_settings": {
            "relationships": [{"name": "于谦"}],
            "family": {"family_members": [{"name": "阿姐"}]},
        },
        "collection_images": {"version": 1, "images": [{"image_id": 999}]},
    })
    repo = StateRepository()
    repo.save_state(game, state)
    assert latest(game) == {"version": 1, "images": []}
    selected = asset(game, "character", "陆明", "player_main")
    with SessionLocal.begin() as db:
        db.add(PortraitSelection(game_id=game, image_id=selected.image_id, is_user_selected=True))
    asset(game, "character", "陆明", "player_main", is_primary=True)
    asset(game, "character", "陆明", "npc_陆明")
    asset(game, "item", " 木盒 ", "item_ 木盒 ")
    visible = {
        ("player", "陆明"): selected,
        ("character", "友人"): asset(game, "character", "友人", "npc_友人"),
        ("character", "于谦"): asset(game, "character", "于谦", "character_于谦"),
        ("character", "阿姐"): asset(game, "character", "阿姐"),
        ("item", " 木盒 "): asset(game, "item", " 木盒 ", "item_ 木盒 "),
        ("landmark", "古桥"): asset(game, "location", "古桥", "landmark_古桥"),
        ("landmark", "旧塔"): asset(game, "landmark", "旧塔"),
    }
    asset(game, "item", " 木盒 ", is_active=False)
    asset(game, "item", "木盒")
    asset(game, "character", "已删除")
    asset(game, "location", "古桥", "location_古桥")
    asset(game, "landmark", "旧塔", "location_旧塔")
    _, other = _create_owned_fixture(language="zh")
    asset(other, "item", " 木盒 ")
    point = SavePointRepository().create_save_point(game, user, state, "旧版")
    assert point
    snap = latest(game)
    assert snap["version"] == 1
    assert len(snap["images"]) == len(visible)
    assert {(r["kind"], r["name"]): (r["image_id"], r["fingerprint"]) for r in snap["images"]} == {
        key: (row.image_id, row.fingerprint()) for key, row in visible.items()
    }
    assert "collection_images" not in SavePointRepository().load_save_point(point, user)


def test_chapter_and_collection_edits_use_committed_images_and_drop_a_deleted_card():
    from src.api.services.collection_edits import collection_edit
    from src.api.session_store import GameLoopSession
    from src.game.game_loop import GameLoop

    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="陆明", items={"木盒": {"description": "木盒"}})
    loop = GameLoop(language="zh")
    loop.player_state = player
    session = GameLoopSession(loop, game, user)
    try:
        first = asset(game, "item", "木盒", "item_木盒")
        assert StateRepository().save_game_progress(game, player)
        assert latest(game)["images"][0]["image_id"] == first.image_id
        second = asset(game, "item", "木盒", "item_木盒")
        with collection_edit(game, session, player, {("items", "木盒")}, generating=False) as draft:
            draft.items["木盒"]["description"] = "旧书院带来的盒子"
        assert latest(game)["images"][0]["image_id"] == second.image_id
        with collection_edit(game, session, player, {("items", "木盒")}, generating=False) as draft:
            del draft.items["木盒"]
        assert latest(game) == {"version": 1, "images": []}
        with SessionLocal() as db:
            assert not db.get(Image, second.image_id).is_active
    finally:
        loop.shutdown()


def test_projected_snapshot_captures_the_current_images_without_inheriting_untrusted_json(temp_db_file):
    from src.services.daily_world_projection import DailyWorldProjectionService
    from tests.test_daily_projection_serial_apply import _seed_game

    engine, _ = temp_db_file
    game, factory = _seed_game(engine)
    with factory.begin() as db:
        row = db.query(GameState).filter_by(game_id=game).one()
        row.state_json = {**row.state_json, "items": {"玉盒": {}}, "collection_images": {"version": 9}}
        image = Image(game_id=game, image_type="item", entity_name="玉盒", storage_path="jade.png", prompt_text="玉")
        db.add(image)
        db.flush()
        image_id = image.image_id
    assert DailyWorldProjectionService(session_factory=factory).apply_ready_for_game(game) == 1
    with factory() as db:
        row = db.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
        assert [ref["image_id"] for ref in row.collection_images["images"]] == [image_id]


def test_origin_rebase_records_only_after_deactivating_the_previous_portrait():
    from tests.test_story_origin_media_invalidation_db import _legacy_origin_state

    user, game = _create_owned_fixture(language="zh")
    old = PlayerState.from_dict({**_legacy_origin_state(), "player_name": "阿衡"})
    repo = StateRepository()
    repo.save_state(game, old)
    asset(game, "character", "阿衡", "player_main", is_primary=True)
    old.character_settings["story_origin"]["revision"] = 2
    with SessionLocal() as db:
        repo.save_story_origin_progress_in_session(db, game, user, old, expected_revision=1)
    assert latest(game) == {"version": 1, "images": []}


def test_rewind_and_its_following_snapshots_do_not_certify_a_future_image():
    user, game = _create_owned_fixture(language="zh")
    repo, points = StateRepository(), SavePointRepository()
    player = PlayerState(player_name="陆明", items={"木盒": {}})
    point = points.create_save_point(game, user, player)
    assert point
    asset(game, "item", "木盒")
    assert repo.save_game_progress(game, player)
    source, payload = points.select_save_point(point, user)
    restored = PlayerState.from_dict(payload)
    assert repo.save_game_progress(game, restored, restore=source)
    assert latest(game) is None
    assert points.create_save_point(game, user, restored)
    assert latest(game) is None


def test_capture_is_one_query_after_the_game_lock_and_rolls_back_with_a_failed_save():
    from contextlib import contextmanager
    from sqlalchemy import event

    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="唐明", items={f"物件{i}": {} for i in range(20)})
    with SessionLocal.begin() as db:
        db.add_all([
            Image(game_id=game, image_type="item", entity_name=name, storage_path=name, prompt_text=name)
            for name in player.items
        ])
    statements = []

    def track(_conn, _cursor, sql, *_args):
        if "FROM images " in " ".join(sql.split()) + " ":
            statements.append("images")
        if sql.startswith("UPDATE games SET updated_at = updated_at"):
            statements.append("lock")
        if sql.startswith("INSERT INTO game_states"):
            statements.append("insert")

    @contextmanager
    def refused():
        raise RuntimeError("reject after flush")
        yield

    engine = SessionLocal.kw["bind"]
    event.listen(engine, "before_cursor_execute", track)
    try:
        assert not StateRepository().save_game_progress(game, player, commit_guard=refused())
    finally:
        event.remove(engine, "before_cursor_execute", track)
    assert statements == ["lock", "images", "insert"]
    with SessionLocal() as db:
        assert db.query(GameState).filter_by(game_id=game).count() == 0


def test_missing_selection_does_not_promote_a_ready_portrait_candidate_or_an_excluded_item():
    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(
        player_name="阿衡", items={"木盒": {}}, collection_exclusions={"items": ["木盒"]},
    )
    asset(game, "item", "木盒")
    legacy = asset(game, "character", "阿衡")
    asset(game, "character", "阿衡", "player_main", metadata_json={"batch_id": 1, "slot_index": 0})
    asset(game, "character", "阿衡", "npc_阿衡")
    point = SavePointRepository().create_save_point(game, user, player)
    assert point
    assert [row["image_id"] for row in latest(game)["images"]] == [legacy.image_id]


def test_capture_reloads_the_image_after_taking_the_lock_even_if_the_session_cached_it():
    from src.database.collection_snapshot import capture_collection_images

    _, game = _create_owned_fixture(language="zh")
    player = PlayerState(items={"木盒": {}})
    original = asset(game, "item", "木盒")
    with SessionLocal() as reader:
        cached = reader.get(Image, original.image_id)
        reader.commit()
        with SessionLocal.begin() as writer:
            changed = writer.get(Image, original.image_id)
            changed.storage_path = "replaced.png"
            changed.version += 1
            current = StoredImage.capture(changed)
        assert StoredImage.capture(cached) == original
        StateRepository._lock_game_for_projection_merge(reader, game)
        captured = capture_collection_images(reader, game, player.to_dict())
        assert captured["images"][0]["fingerprint"] == current.fingerprint() != original.fingerprint()


def test_snapshot_waits_for_the_writer_and_sees_its_committed_version():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from sqlalchemy import event

    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(items={"木盒": {}})
    older = asset(game, "item", "木盒")
    newer = asset(game, "item", "木盒", is_active=False)
    waiting = Event()

    def observe(_conn, _cursor, sql, *_args):
        if sql.startswith("UPDATE games SET updated_at = updated_at"):
            waiting.set()

    engine = SessionLocal.kw["bind"]
    with ThreadPoolExecutor(max_workers=1) as writes:
        with SessionLocal.begin() as db:
            StateRepository._lock_game_for_projection_merge(db, game)
            db.get(Image, older.image_id).is_active = False
            db.get(Image, newer.image_id).is_active = True
            db.flush()
            event.listen(engine, "before_cursor_execute", observe)
            try:
                result = writes.submit(SavePointRepository().create_save_point, game, user, player)
                assert waiting.wait(4) and not result.done()
            finally:
                event.remove(engine, "before_cursor_execute", observe)
        assert result.result(timeout=5)
    assert [row["image_id"] for row in latest(game)["images"]] == [newer.image_id]


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize(
    "name,raw",
    [("旧物", "{"), ("瓷盘", "{"), ("瓷盘", "[" * 1000 + "]" * 1000),
     ("瓷盘", '{"slot_index":[1]}'), ("瓷盘", b"\xff"), ("瓷盘", "[]")],
    ids=["unrelated", "visible", "too_deep", "invalid_scope", "bytes", "wrong_shape"],
)
def test_unreadable_image_metadata_cannot_cost_a_story_snapshot(manual, name, raw):
    from src.services.collection_service import CollectionService

    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(
        player_name="陆明", items={"木盒": {}, "瓷盘": {}},
        round_history=[{"event_description": "归舟靠岸。"}],
    )
    kept = asset(game, "item", "木盒")
    if name in player.items:
        asset(game, "item", name)  # An older version cannot stand in for the broken one.
    broken = asset(game, "item", name)
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql(
            "UPDATE images SET metadata_json=? WHERE image_id=?", (raw, broken.image_id)
        )

    if manual:
        assert SavePointRepository().create_save_point(game, user, player)
    else:
        assert StateRepository().save_game_progress(game, player)

    with SessionLocal() as db:
        row = db.query(GameState).filter_by(game_id=game).one()
        assert row.state_json["round_history"] == player.round_history
        assert [ref["image_id"] for ref in row.collection_images["images"]] == [kept.image_id]
        cards = CollectionService(db).get_collection(game, player).items
        assert {card.name for card in cards if card.image_url} == {"木盒"}


@pytest.mark.parametrize("fallback", [False, True])
def test_portrait_candidates_and_wrong_subjects_are_never_shown_or_saved(fallback):
    from src.services.collection_service import CollectionService

    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="陆明", characters={"友人": {"name": "友人"}})
    expected = {}
    if fallback:
        expected["陆明"] = asset(game, "character", "陆明")
        expected["友人"] = asset(game, "character", "友人", "npc_友人")
    asset(game, "character", "陆明", "npc_陆明")
    asset(game, "character", "陆明", "player_main", metadata_json={"batch_id": 17})
    asset(game, "character", "友人", "player_main", is_primary=True)

    assert SavePointRepository().create_save_point(game, user, player)
    assert {ref["name"]: ref["image_id"] for ref in latest(game)["images"]} == {
        name: image.image_id for name, image in expected.items()
    }
    with SessionLocal() as db:
        characters = CollectionService(db).get_collection(game, player).characters
        assert {card.name: card.image_url for card in characters if card.image_generated} == {
            name: f"/api/images/file/{image.storage_path}" for name, image in expected.items()
        }


def test_initial_player_is_not_replaced_by_the_same_named_npc_or_a_settings_alias():
    from src.database.models import Game
    from src.services.collection_service import CollectionService

    user, game = _create_owned_fixture(language="zh")
    with SessionLocal.begin() as db:
        db.get(Game, game).initial_state = {"player_name": "陆明"}
    player = PlayerState(
        player_name="", characters={"陆明": {"name": "陆明"}},
        character_settings={"player_name": "另一人"},
    )
    kept = asset(game, "character", "陆明", "player_main", is_primary=True)
    asset(game, "character", "陆明", "npc_陆明")
    assert SavePointRepository().create_save_point(game, user, player)
    assert [(r["kind"], r["image_id"]) for r in latest(game)["images"]] == [
        ("player", kept.image_id)
    ]
    with SessionLocal() as db:
        cards = CollectionService(db).get_collection(game, player).characters
        assert [(c.role, c.name, c.image_url) for c in cards] == [
            ("主角", "陆明", f"/api/images/file/{kept.storage_path}")
        ]
    assert player.player_name == ""


@pytest.mark.parametrize("chosen", [True, False])
@pytest.mark.parametrize("raw", ["{", '{"batch_id":17,"slot_index":[3]}'])
def test_unreadable_choice_never_promotes_an_older_portrait_or_displaces_another_card(chosen, raw):
    from src.services.collection_service import CollectionService

    user, game = _create_owned_fixture(language="zh")
    state = PlayerState(player_name="陆明", characters={"友人": {"name": "友人"}})
    old = asset(game, "character", "陆明")
    npc = asset(game, "character", "友人", "npc_友人")
    portrait = asset(game, "character", "陆明", "player_main")
    wrong = asset(game, "character", "友人", "player_main", is_primary=True)
    with SessionLocal.begin() as db:
        if chosen:
            db.add(PortraitSelection(game_id=game, image_id=portrait.image_id, is_user_selected=True))
        for image in (portrait, wrong):
            db.connection().exec_driver_sql(
                "UPDATE images SET metadata_json=? WHERE image_id=?", (raw, image.image_id)
            )

    assert SavePointRepository().create_save_point(game, user, state)
    expected = {"友人": npc} if chosen else {"友人": npc, "陆明": old}
    assert {ref["name"]: ref["image_id"] for ref in latest(game)["images"]} == {
        name: image.image_id for name, image in expected.items()
    }
    with SessionLocal() as db:
        if chosen:
            assert db.get(PortraitSelection, game).image_id == portrait.image_id
        cards = CollectionService(db).get_collection(game, state).characters
        assert {c.name: c.image_url for c in cards if c.image_url} == {
            name: f"/api/images/file/{image.storage_path}" for name, image in expected.items()
        }


@pytest.mark.parametrize("value", ["bad-date", b"\xff"])
def test_unreadable_typed_image_field_does_not_cancel_the_story_or_bind_an_older_card(value):
    _, game = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="陆明", items={"旧物": {}}, round_history=[{"event_description": "潮退。"}])
    asset(game, "item", "旧物")
    broken = asset(game, "item", "旧物")
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql(
            "UPDATE images SET created_at=? WHERE image_id=?", (value, broken.image_id)
        )
    assert StateRepository().save_game_progress(game, player)
    with SessionLocal() as db:
        row = db.query(GameState).filter_by(game_id=game).one()
        assert row.state_json["round_history"] == player.round_history
        assert row.collection_images is None


@pytest.mark.parametrize("kind,name", [("character", "友人"), ("item", "木盒"), ("landmark", "古桥")])
def test_deletion_breaks_the_connection_to_old_jobs_and_images_even_before_file_cleanup(kind, name):
    from src.api.services.collection_edits import collection_edit
    from src.api.session_store import GameLoopSession
    from src.database.models import CollectionImageJob
    from src.game.game_loop import GameLoop
    from src.services.collection_service import CollectionService

    user, game = _create_owned_fixture(language="zh")
    field = kind + "s"
    player = PlayerState(player_name="陆明", **{field: {name: {"name": name}}})
    loop = GameLoop(language="zh")
    loop.player_state = player
    session = GameLoopSession(loop, game, user)
    try:
        old = asset(game, kind, name)
        job = uuid4().hex
        with SessionLocal.begin() as db:
            db.add(CollectionImageJob(
                job_id=job, game_id=game, user_id=user, entity_type=kind, name=name,
                active_key=job, request_digest=job, status="running", redraw=True,
            ))
        assert StateRepository().save_game_progress(game, player)
        keys = {(field, name)}
        if kind == "character":
            keys.add(("relationships", name))
        with SessionLocal() as db:
            service = CollectionService(db)
            with collection_edit(game, session, player, keys, generating=False) as draft:
                assert getattr(service, "delete_" + kind)(game, name, draft, delete_images=False)
            with collection_edit(game, session, player, keys, generating=False, creating=kind == "item") as draft:
                getattr(service, "create_" + kind)(draft, name)
        assert name in getattr(player, field)
        with SessionLocal() as db:
            assert not db.get(Image, old.image_id).is_active
            pending = db.get(CollectionImageJob, job)
            assert pending.status == "cancelled" and pending.active_key is None
        assert latest(game) == {"version": 1, "images": []}
    finally:
        loop.shutdown()


def test_rolled_back_deletion_leaves_the_live_card_and_its_job_unchanged():
    from fastapi import HTTPException

    from src.api.services.collection_edits import collection_edit
    from src.api.session_store import GameLoopSession
    from src.database.models import CollectionImageJob
    from src.game.game_loop import GameLoop

    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="陆明", items={"玉佩": {}})
    loop = GameLoop(language="zh")
    loop.player_state = player
    session = GameLoopSession(loop, game, user)
    old = asset(game, "item", "玉佩")
    job = uuid4().hex
    try:
        assert StateRepository().save_game_progress(game, player)
        with SessionLocal.begin() as db:
            db.add(CollectionImageJob(
                job_id=job, game_id=game, user_id=user, entity_type="item", name="玉佩",
                active_key=job, request_digest=job, status="running", redraw=True,
            ))
            db.connection().exec_driver_sql(
                "CREATE TRIGGER reject_collection_snapshot BEFORE INSERT ON game_states "
                "BEGIN SELECT RAISE(ABORT, 'snapshot refused'); END"
            )
        try:
            with pytest.raises(HTTPException) as error:
                with collection_edit(game, session, player, {("items", "玉佩")}, generating=False) as draft:
                    del draft.items["玉佩"]
            assert error.value.status_code == 500
        finally:
            with SessionLocal.begin() as db:
                db.connection().exec_driver_sql("DROP TRIGGER reject_collection_snapshot")
        assert player.items == {"玉佩": {}}
        with SessionLocal() as db:
            assert db.get(Image, old.image_id).is_active
            pending = db.get(CollectionImageJob, job)
            assert pending.status == "running" and pending.active_key == job
            assert db.query(GameState).filter_by(game_id=game).count() == 1
    finally:
        loop.shutdown()


@pytest.mark.parametrize("saved_name", [None, ""])
def test_legacy_edit_keeps_the_initial_profile_and_its_selected_card(saved_name):
    from src.api.services.collection_edits import collection_edit
    from src.api.session_store import GameLoopSession
    from src.database.models import Game
    from src.game.game_loop import GameLoop

    user, game = _create_owned_fixture(language="zh")
    state = PlayerState(
        player_name="陆明", character_settings={"player_name": "旧名"},
        characters={"陆明": {"name": "陆明"}, "友人": {"name": "友人"}},
    )
    with SessionLocal.begin() as db:
        db.get(Game, game).initial_state = {"player_name": "陆明"}
        db.add(GameState(
            game_id=game, age=20, week=0, state_json={**state.to_dict(), "player_name": saved_name},
        ))
    portrait = asset(game, "character", "陆明", "player_main", is_primary=True)
    asset(game, "character", "陆明", "npc_陆明")
    loop = GameLoop(language="zh")
    loop.player_state = state
    session = GameLoopSession(loop, game, user)
    try:
        with collection_edit(game, session, state, {("characters", "友人")}, generating=False) as draft:
            del draft.characters["友人"]
        assert [(r["kind"], r["image_id"]) for r in latest(game)["images"]] == [
            ("player", portrait.image_id)
        ]
    finally:
        loop.shutdown()


@pytest.mark.parametrize("writer", ["chapter", "point", "state"])
@pytest.mark.parametrize(
    "column", ["entity_name", "entity_key", "storage_path", "storage_type", "created_at", "version", "metadata_json",
               "is_primary", "is_active"]
)
def test_unrelated_bad_text_cannot_block_a_save_or_cancel_a_visible_card(writer, column):
    user, game = _create_owned_fixture(language="zh")
    state = PlayerState(player_name="陆明", items={"木盒": {}}, round_history=[{"event_description": "旧章。"}])
    kept = asset(game, "item", "木盒")
    repo = StateRepository()
    assert repo.save_game_progress(game, state)
    broken = asset(game, "item", "旧物")
    with SessionLocal.begin() as db:
        # SQLite can persist invalid UTF-8 as TEXT, distinct from a BLOB.
        db.connection().exec_driver_sql(
            f"UPDATE images SET {column}=CAST(? AS TEXT) WHERE image_id=?", (b"\xff", broken.image_id)
        )
    state.round_history = [{"event_description": "水涨船行。"}]
    if writer == "chapter":
        assert repo.save_game_progress(game, state)
    elif writer == "point":
        assert SavePointRepository().create_save_point(game, user, state)
    else:
        repo.save_state(game, state)
    with SessionLocal() as db:
        row = db.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
        assert row.state_json["round_history"] == state.round_history
        assert [i["image_id"] for i in row.collection_images["images"]] == [kept.image_id]


@pytest.mark.parametrize("flag", [0, 2, -1, "false", "legacy", 1])
@pytest.mark.parametrize("chosen", [False, True])
def test_batch_portrait_requires_an_exact_primary_flag_or_explicit_selection(flag, chosen):
    from src.database.models import PortraitCandidateBatch, PortraitCandidateSlot, PortraitImageGenerationJob
    from src.services.collection_service import CollectionService

    user, game = _create_owned_fixture(language="zh")
    state = PlayerState(player_name="陆明")
    legacy = asset(game, "character", "陆明")
    candidate = asset(game, "character", "陆明", "player_main")
    with SessionLocal.begin() as db:
        job = PortraitImageGenerationJob(game_id=game, user_id=user, request_json={})
        db.add(job)
        db.flush()
        batch = PortraitCandidateBatch(game_id=game, user_id=user, job_id=job.job_id, mode="fresh")
        db.add(batch)
        db.flush()
        db.add(PortraitCandidateSlot(
            batch_id=batch.batch_id, slot_index=0, image_id=candidate.image_id, status="ready",
        ))
        if chosen:
            db.add(PortraitSelection(game_id=game, image_id=candidate.image_id, is_user_selected=True))
        db.connection().exec_driver_sql(
            "UPDATE images SET is_primary=? WHERE image_id=?", (flag, candidate.image_id)
        )
    expected = candidate if chosen or flag == 1 else legacy
    assert SavePointRepository().create_save_point(game, user, state)
    assert [i["image_id"] for i in latest(game)["images"]] == [expected.image_id]
    with SessionLocal() as db:
        (player,) = CollectionService(db).get_collection(game, state).characters
        assert player.image_fingerprint == expected.fingerprint()


@pytest.mark.parametrize("column", ["entity_key", "storage_path", "storage_type", "created_at", "version"])
def test_broken_visible_card_cannot_bind_an_older_version_or_authorize_a_write(column):
    from src.services.image.collection_keys import visible_card_images
    from src.services.image.ownership import ImageWriteConflict

    _, game = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="陆明", items={"木盒": {}})
    asset(game, "item", "木盒")
    broken = asset(game, "item", "木盒")
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql(
            f"UPDATE images SET {column}=CAST(? AS TEXT) WHERE image_id=?", (b"\xff", broken.image_id)
        )
    assert StateRepository().save_game_progress(game, player)
    assert not (latest(game) or {}).get("images")
    with SessionLocal() as db:
        assert not list(visible_card_images(db, game, player_name="陆明"))
        with pytest.raises(ImageWriteConflict):
            list(visible_card_images(db, game, player_name="陆明", image_type="item",
                                     entity_name="木盒", for_write=True))


def test_real_storage_query_failure_is_not_treated_as_damaged_legacy_text(db_session):
    from sqlalchemy.exc import OperationalError
    from src.database.collection_snapshot import capture_collection_images

    db_session.connection().exec_driver_sql("ALTER TABLE images RENAME TO migrating_images")
    try:
        with pytest.raises(OperationalError, match="no such table"):
            capture_collection_images(db_session, 1, {"player_name": "陆明"})
    finally:
        db_session.connection().exec_driver_sql("ALTER TABLE migrating_images RENAME TO images")


@pytest.mark.parametrize("key", ["npc_陆明", "player_main"])
def test_broken_unrelated_portrait_cannot_hide_the_legal_image_with_the_same_name(key):
    from src.services.collection_service import CollectionService

    _, game = _create_owned_fixture(language="zh")
    state = PlayerState(player_name="陆明")
    old = asset(game, "character", "陆明")
    other = asset(game, "character", "陆明", key, metadata_json={"batch_id": 42})
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql(
            "UPDATE images SET storage_path=CAST(? AS TEXT) WHERE image_id=?", (b"\xff", other.image_id)
        )
    assert StateRepository().save_game_progress(game, state)
    assert [i["image_id"] for i in latest(game)["images"]] == [old.image_id]
    with SessionLocal() as db:
        (card,) = CollectionService(db).get_collection(game, state).characters
        assert card.image_fingerprint == old.fingerprint()


_LEGACY_LANGUAGES = [("zh", "陆明", "木盒"), ("en", "Alex", "Wooden box")]


def _legacy_display_only(factory, game, name, item, image_id):
    from src.services.image.collection_keys import visible_card_images

    with factory() as db:
        head = db.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
        assert head.state_json["save_branch"] == "restored"
        assert "_collection_rewind" not in head.state_json
        assert [image.image_id for _, _, image in visible_card_images(
            db, game, player_name=name, image_type="item", entity_name=item, branch="restored",
        )] == [image_id]
        assert head.collection_images is None
        assert db.query(GameState).filter(
            GameState.state_id == head.state_id, GameState.collection_images.is_(None),
        ).count() == 1


@pytest.mark.parametrize("language,name,item", _LEGACY_LANGUAGES)
@pytest.mark.parametrize("route", ["progress", "state", "manual", "edit", "origin"])
def test_legacy_branch_art_remains_visible_without_certifying_it(language, name, item, route):
    from src.api.services.collection_edits import collection_edit
    from src.api.session_store import GameLoopSession
    from src.game.game_loop import GameLoop
    from tests.test_story_origin_media_invalidation_db import _legacy_origin_state

    user, game = _create_owned_fixture(language=language)
    player = PlayerState.from_dict({
        **_legacy_origin_state(), "save_branch": "restored", "player_name": name,
        "items": {item: {"description": item}},
    })
    with SessionLocal.begin() as db:
        db.add(GameState(game_id=game, week=player.week, age=player.age, state_json=player.to_dict()))
    old = asset(game, "item", item, f"item_{item}")
    _legacy_display_only(SessionLocal, game, name, item, old.image_id)
    repo = StateRepository()
    if route == "progress":
        assert repo.save_game_progress(game, player)
    elif route == "state":
        repo.save_state(game, player)
    elif route == "manual":
        assert SavePointRepository().create_save_point(game, user, player)
    elif route == "edit":
        loop = GameLoop(language=language)
        loop.player_state = player
        try:
            session = GameLoopSession(loop, game, user)
            with collection_edit(game, session, player, {("items", item)}, generating=False) as draft:
                draft.items[item]["description"] = f"{item} 2"
        finally:
            loop.shutdown()
            loop.ai_generator.ai_client.client.close()
    else:
        player.character_settings["story_origin"]["revision"] = 2
        with SessionLocal() as db:
            repo.save_story_origin_progress_in_session(db, game, user, player, expected_revision=1)
    _legacy_display_only(SessionLocal, game, name, item, old.image_id)
    assert SavePointRepository().create_save_point(game, user, player)
    _legacy_display_only(SessionLocal, game, name, item, old.image_id)


@pytest.mark.parametrize("language,name,item", _LEGACY_LANGUAGES)
def test_daily_projection_never_adopts_uncertain_legacy_art(temp_db_file, language, name, item):
    from src.database.models import Game
    from src.services.daily_world_projection import DailyWorldProjectionService
    from tests.test_daily_projection_serial_apply import _seed_game

    game, factory = _seed_game(temp_db_file[0])
    with factory.begin() as db:
        row = db.query(GameState).filter_by(game_id=game).one()
        db.get(Game, game).language = language
        row.state_json = {
            **row.state_json, "items": {item: {}}, "player_name": name, "save_branch": "restored",
        }
        old = Image(game_id=game, image_type="item", entity_name=item, storage_path="old.png", prompt_text="old")
        db.add(old)
        db.flush()
        image_id = old.image_id
    assert DailyWorldProjectionService(session_factory=factory).apply_ready_for_game(game) == 1
    _legacy_display_only(factory, game, name, item, image_id)


@pytest.mark.parametrize("language,name,item", _LEGACY_LANGUAGES)
def test_legacy_branch_binds_only_verified_visible_new_art(language, name, item):
    from src.database.collection_snapshot import record_publication

    user, game = _create_owned_fixture(language=language)
    player = PlayerState(player_name=name, items={item: {}, "A": {}}, save_branch="restored")
    with SessionLocal.begin() as db:
        db.add(GameState(game_id=game, age=player.age, week=player.week, state_json=player.to_dict()))
    fresh = asset(game, "item", item, f"item_{item}")
    peer = asset(game, "item", "A", "item_A")
    with SessionLocal.begin() as db:
        record_publication(db.get(Image, fresh.image_id), "restored")
        record_publication(db.get(Image, peer.image_id), "different")
    points = SavePointRepository()
    for _ in range(2):
        point = points.create_save_point(game, user, player)
        source, _ = points.select_save_point(point, user)
        assert [ref.image_id for ref in source.images] == [fresh.image_id]
        assert source.knows_collection_card("item", item)
        assert not source.knows_collection_card("item", "A")
    # A higher-ranked legacy row is visible to the old reader. Do not record
    # either that uncertain version or a verified but hidden one in its place.
    late = asset(game, "item", item, f"item_{item}")
    assert points.create_save_point(game, user, player)
    _legacy_display_only(SessionLocal, game, name, item, late.image_id)

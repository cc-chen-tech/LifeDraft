"""The user's confirmation covers the same story and collection they previewed."""

import pytest

from scripts.model_smoke import _create_owned_fixture
from src.database.models import GameState, SessionLocal
from src.database.save_point_repository import SavePointRepository
from src.database.state_repository import StaleGameState, StateRepository
from src.game.state import PlayerState

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("manual", [True, False])
def test_changed_collection_alone_invalidates_the_preview_even_for_identical_prose(manual):
    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="陆明", items={"木盒": {}})
    states, points = StateRepository(), SavePointRepository()
    if manual:
        key = points.create_save_point(game, user, player)
    else:
        states.save_state(game, player)
        with SessionLocal() as db:
            key = db.query(GameState.state_id).filter_by(game_id=game).scalar()
    assert key and states.save_game_progress(game, player)
    source, data = points.select_save_point(key, user)
    assert "collection_images" not in data
    with SessionLocal.begin() as db:
        row = db.get(GameState, key)
        assert row.collection_images == {"version": 1, "images": []}
        row.collection_images = None
    with pytest.raises(StaleGameState, match="stale_restore_source"):
        states.save_game_progress(game, player, restore=source)
    with SessionLocal() as db:
        assert db.query(GameState).filter_by(game_id=game).count() == 2
    assert player.save_branch is None


@pytest.mark.parametrize("raw", ["{", b"\xff", "[" * 1500 + "]" * 1500, '{"version":2}'],
                         ids=["json", "bytes", "depth", "future"])
def test_unreadable_sidecar_does_not_block_story_or_authorize_an_import(raw):
    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="陆明", round_history=[{"event_description": "水到桥边。"}])
    states, points = StateRepository(), SavePointRepository()
    key = points.create_save_point(game, user, player)
    assert key
    with SessionLocal.begin() as db:
        row = db.get(GameState, key)
        row.state_json = {**row.state_json, "collection_images": {"version": 1, "images": []}}
        db.connection().exec_driver_sql(
            "UPDATE game_states SET collection_images=? WHERE state_id=?", (raw, key)
        )
    assert len(points.list_save_points(game, user)) == 1
    preview, data = points.select_save_point(key, user)
    assert preview.images is None and "collection_images" not in data
    assert data["round_history"] == player.round_history
    assert states.save_game_progress(game, PlayerState.from_dict(data), restore=preview)


def test_changing_invalid_media_between_preview_and_confirm_still_requires_a_new_preview():
    user, game = _create_owned_fixture(language="zh")
    states, points = StateRepository(), SavePointRepository()
    player = PlayerState(player_name="陆明")
    key = points.create_save_point(game, user, player)
    assert key

    def replace_images(value):
        with SessionLocal.begin() as db:
            db.connection().exec_driver_sql(
                "UPDATE game_states SET collection_images=? WHERE state_id=?", (value, key)
            )

    replace_images(b"\xfa")
    source, _ = points.select_save_point(key, user)
    replace_images(b"\xfb")
    with pytest.raises(StaleGameState, match="stale_restore_source"):
        states.save_game_progress(game, player, restore=source)
    assert player.save_branch is None


def test_selected_source_cannot_be_substituted_by_the_newer_card_of_the_same_name():
    from dataclasses import replace

    from src.database.models import Image
    from tests.test_collection_snapshot_refs import asset, latest

    user, game = _create_owned_fixture(language="zh")
    states, points = StateRepository(), SavePointRepository()
    player = PlayerState(player_name="陆明", items={"木盒": {}})
    old = asset(game, "item", "木盒")
    first = points.create_save_point(game, user, player)
    with SessionLocal.begin() as db:
        db.get(Image, old.image_id).is_active = False
    new = asset(game, "item", "木盒")
    second = points.create_save_point(game, user, player)
    assert first and second
    source, data = points.select_save_point(first, user)
    current, _ = points.select_save_point(second, user)
    assert source.state_id == first and source.head_id == second
    assert [(i.image_id, i.fingerprint) for i in source.images] == [(old.image_id, old.fingerprint())]
    assert [i.image_id for i in current.images] == [new.image_id]
    assert points.select_save_point(first, user + 1) is None
    restored = PlayerState.from_dict(data)
    with pytest.raises(StaleGameState, match="stale_restore_source"):
        states.save_game_progress(game, restored, restore=replace(source, images=current.images))
    assert states.save_game_progress(game, restored, restore=source)
    assert latest(game) is None


@pytest.mark.parametrize("bad_name", ["CAST(X'80' AS TEXT)", "X'80'", "''"])
def test_unknown_card_name_limits_absence_claims_to_known_roles(bad_name):
    from tests.test_collection_snapshot_refs import asset, latest

    user, game = _create_owned_fixture(language="zh")
    points = SavePointRepository()
    state = PlayerState(
        player_name="陆明", characters={"旧人": {}, "阿绮": {}}, items={"信物": {}, "空盒": {}},
    )
    kept = asset(game, "character", "阿绮", "npc_阿绮")
    broken = asset(game, "character", "旧人", "npc_旧人")
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql(
            f"UPDATE images SET entity_name={bad_name} WHERE image_id=?", (broken.image_id,)
        )
    key = points.create_save_point(game, user, state)
    assert key
    source, _ = points.select_save_point(key, user)
    assert [ref.image_id for ref in source.images] == [kept.image_id]
    assert "character" in latest(game)["unknown"]
    assert source.knows_collection_card("character", "阿绮")
    assert not source.knows_collection_card("character", "旧人")
    assert source.knows_collection_card("item", "空盒")


def test_unknown_card_is_not_explicit_absence_or_a_changeable_confirmation_token():
    from dataclasses import replace

    from tests.test_collection_snapshot_refs import asset, latest

    user, game = _create_owned_fixture(language="zh")
    points, states = SavePointRepository(), StateRepository()
    player = PlayerState(player_name="陆明", items={"玉盒": {}})
    empty_key = points.create_save_point(game, user, player)
    empty, _ = points.select_save_point(empty_key, user)
    assert empty.images == () and empty.knows_collection_card("item", "玉盒")
    broken = asset(game, "item", "玉盒")
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql(
            "UPDATE images SET metadata_json='{' WHERE image_id=?", (broken.image_id,)
        )
    unknown_key = points.create_save_point(game, user, player)
    unknown, _ = points.select_save_point(unknown_key, user)
    assert latest(game) is None and unknown.images is None
    assert not unknown.knows_collection_card("item", "玉盒")
    player.items["信物"] = {}
    asset(game, "item", "信物")
    partial_key = points.create_save_point(game, user, player)
    partial, _ = points.select_save_point(partial_key, user)
    assert partial.unknown_cards and not partial.knows_collection_card("item", "玉盒")
    with pytest.raises(StaleGameState, match="stale_restore_source"):
        states.save_game_progress(game, player, restore=replace(partial, unknown_cards=frozenset()))
    assert states.save_game_progress(game, player, restore=partial)
    assert latest(game) is None


@pytest.mark.parametrize("kind,key,expected", [
    ("character", "npc_旧人", {"character"}),
    ("character", "player_main", {"player"}),
    ("character", "", {"player", "character"}),
    ("location", "landmark_古桥", {"landmark"}),
    ("landmark", "landmark_古桥", {"landmark"}),
    ("location", "location_古桥", set()),
])
def test_broken_name_does_not_make_an_unrelated_role_unknown(kind, key, expected):
    from tests.test_collection_snapshot_refs import asset, latest

    user, game = _create_owned_fixture(language="zh")
    points = SavePointRepository()
    state = PlayerState(
        player_name="陆明", characters={"旧人": {}}, items={"信物": {}}, landmarks={"古桥": {}},
    )
    kept = asset(game, "item", "信物")
    broken = asset(game, kind, "旧人" if kind == "character" else "古桥", key)
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql(
            "UPDATE images SET entity_name=CAST(X'80' AS TEXT) WHERE image_id=?", (broken.image_id,)
        )
    point = points.create_save_point(game, user, state)
    assert point
    source, _ = points.select_save_point(point, user)
    assert [ref.image_id for ref in source.images] == [kept.image_id]
    assert set(latest(game).get("unknown", ())) == expected


@pytest.mark.parametrize("kind", ["landmark", "location"])
def test_damaged_location_key_cannot_grant_landmark_ownership_or_prove_absence(kind):
    from tests.test_collection_snapshot_refs import asset

    user, game = _create_owned_fixture(language="zh")
    points = SavePointRepository()
    state = PlayerState(player_name="陆明", items={"信物": {}}, landmarks={"古桥": {}, "旧塔": {}})
    kept = asset(game, "item", "信物")
    broken = asset(game, kind, "古桥", "landmark_古桥")
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql(
            "UPDATE images SET entity_key=CAST(X'80' AS TEXT) WHERE image_id=?", (broken.image_id,)
        )
    point = points.create_save_point(game, user, state)
    assert point
    source, _ = points.select_save_point(point, user)
    assert [ref.image_id for ref in source.images] == [kept.image_id]
    assert not source.knows_collection_card("landmark", "古桥")
    assert source.knows_collection_card("landmark", "旧塔")


def test_invalid_or_contradictory_uncertainty_never_becomes_explicit_absence():
    from src.database.collection_snapshot import card_key, read_collection_images

    ref = {"kind": "item", "name": "信物", "image_id": 4, "fingerprint": "a" * 64}
    for marker in (None, "item", ["other"], [1], [[]], ["player", "player"], [card_key("item", "信物")]):
        assert read_collection_images({"version": 1, "images": [ref], "unknown": marker}) is None
    assert read_collection_images({"version": 1, "images": [], "unknown": ["item"]}) is None

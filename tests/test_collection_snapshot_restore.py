"""A confirmed rewind restores only the exact, still usable collection media."""

from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException
import pytest

from scripts.model_smoke import _create_owned_fixture
from src.ai.image_generator import _LOCAL_E2E_IMAGE_BYTES
from src.api.services.save_point_preview import confirm_preview, open_preview
from src.api.session_store import session_store
from src.database.models import (
    Game,
    GameState,
    Image,
    PortraitCandidateBatch,
    PortraitCandidateSlot,
    PortraitImageGenerationJob,
    PortraitSelection,
    SessionLocal,
)
from src.database.save_point_repository import SavePointRepository
from src.database.singletons import get_game_db
from src.database.state_repository import StateRepository
from src.game.state import PlayerState
from src.services.image.ownership import StoredImage
from src.services.portrait_selection import selected_portrait
from tests import test_collection_image_receipts as receipts
from tests.test_collection_snapshot_refs import latest

slow_models = receipts.slow_models
pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("slow_models")]


def picture(db, folder, game, kind, name, key=None, **fields):
    path = folder / str(game) / kind / f"{uuid4().hex}.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_LOCAL_E2E_IMAGE_BYTES)
    row = Image(
        game_id=game, image_type=kind, entity_name=name, entity_key=key,
        storage_path=str(path), storage_type="local", prompt_text="synthetic", **fields,
    )
    db.add(row)
    db.flush()
    return row.image_id


def active(game):
    with SessionLocal() as db:
        return {key for (key,) in db.query(Image.image_id).filter_by(game_id=game, is_active=True)}


def confirm(game, user, key):
    preview = open_preview(key, user)
    try:
        token = preview.preview.etag
        assert confirm_preview(get_game_db(), game, user, token)
        branch = preview.game_loop.get_state().save_branch
        assert branch
        with pytest.raises(HTTPException) as exc:
            confirm_preview(get_game_db(), game, user, token)
        assert exc.value.status_code == 409
        return preview.game_loop.get_state()
    finally:
        session_store.remove(game, user)
        preview.game_loop.shutdown()


def test_round_trip_restores_only_the_locked_snapshots_cards_and_keeps_unrelated_gallery(tmp_path):
    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(
        player_name="陆明", items={" 木盒 ": {}}, landmarks={"古桥": {}},
        character_settings={"relationships": [{"name": "于谦"}]},
    )
    points = SavePointRepository()
    with SessionLocal.begin() as db:
        old = {
            picture(db, tmp_path, game, "item", " 木盒 "),
            picture(db, tmp_path, game, "location", "古桥", "landmark_古桥"),
            picture(db, tmp_path, game, "character", "于谦", "npc_于谦"),
        }
        unrelated = {
            picture(db, tmp_path, game, "location", "古桥", "location_古桥"),
            picture(db, tmp_path, game, "item", "木盒"),
            picture(db, tmp_path, game, "character", "旁人"),
        }
    first = points.create_save_point(game, user, player)
    assert first
    expected = latest(game)
    with SessionLocal.begin() as db:
        for key in old:
            row = db.get(Image, key)
            row.is_active = False
            row.metadata_json = {"caption": "保留", "_collection_retired": StoredImage.capture(row).fingerprint()}
        future = {
            picture(db, tmp_path, game, "item", " 木盒 "),
            picture(db, tmp_path, game, "landmark", "古桥"),
            picture(db, tmp_path, game, "character", "于谦"),
            picture(db, tmp_path, game, "item", "新剑"),
        }
    player.items["新剑"] = {}
    second = points.create_save_point(game, user, player)
    assert second and active(game) == future | unrelated
    restored = confirm(game, user, first)
    assert active(game) == old | unrelated
    assert latest(game) == expected
    third = points.create_save_point(game, user, restored)
    assert third and latest(game) == expected
    with SessionLocal() as db:
        assert all(db.get(Image, key).metadata_json == {"caption": "保留"} for key in old)
    confirm(game, user, second)
    assert active(game) == future | unrelated
    confirm(game, user, third)
    assert active(game) == old | unrelated
    assert len(list(tmp_path.rglob("*.png"))) == len(old | future | unrelated)


@pytest.mark.parametrize(
    "case", ["projected", "linked", "old_only", "empty", "directory", "not_image", "escaped", "outside", "cycle"]
)
def test_rewind_checks_the_published_file_and_keeps_other_cards(tmp_path, tmp_path_factory, case):
    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="陆明", items={"木盒": {}}, landmarks={"古桥": {}})
    previous = tmp_path_factory.mktemp("old") / "data" / "images"
    with SessionLocal.begin() as db:
        kept = picture(db, tmp_path, game, "landmark", "古桥")
        saved = picture(db, tmp_path, game, "item", "木盒")
        row = db.get(Image, saved)
        local = Path(row.storage_path)
        old = previous / local.relative_to(tmp_path)
        old.parent.mkdir(parents=True)
        outside = previous.parent / "outside.png"
        if case == "outside":
            row.storage_path = str(outside)
        elif case in ("projected", "linked", "old_only"):
            row.storage_path = str(old)
    key = SavePointRepository().create_save_point(game, user, player)
    assert key
    if case == "linked":
        source = local.rename(local.with_name("source.png"))
        local.symlink_to(source)
    elif case == "old_only":
        local.rename(old)
    elif case == "directory":
        local.unlink()
        local.mkdir()
    elif case in ("empty", "not_image"):
        local.write_bytes(b"" if case == "empty" else b"not an image")
    elif case in ("escaped", "outside"):
        local.rename(outside)
        if case == "escaped":
            local.symlink_to(outside)
    elif case == "cycle":
        local.unlink()
        local.symlink_to(local)
    with SessionLocal.begin() as db:
        db.get(Image, saved).is_active = False
        picture(db, tmp_path, game, "item", "木盒")

    restored = confirm(game, user, key)
    assert "木盒" in restored.items
    expected = {kept, saved} if case in ("projected", "linked") else {kept}
    assert active(game) == expected
    assert {r["image_id"] for r in latest(game)["images"]} == expected


@pytest.mark.parametrize("owner", ["shared", "foreign", "missing", "round_scene", "noncanonical"])
def test_rewind_keeps_only_gallery_files_the_player_can_read(tmp_path, owner):
    user, game = _create_owned_fixture(language="zh")
    _, other = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="陆明", items={"木盒": {}})
    with SessionLocal.begin() as db:
        if owner == "shared":
            db.get(Game, other).user_id = user
        old = picture(db, tmp_path, game, "item", "木盒")
        row = db.get(Image, old)
        directory = {"missing": other + 1, "round_scene": game, "noncanonical": f"0{game}"}.get(owner, other)
        folder = tmp_path / str(directory) / ("round_scene" if owner == "round_scene" else "item")
        folder.mkdir(parents=True)
        row.storage_path = str(Path(row.storage_path).rename(folder / "shared.png"))

    point = SavePointRepository().create_save_point(game, user, player)
    assert point and "木盒" in confirm(game, user, point).items
    assert active(game) == ({old} if owner == "shared" else set())


@pytest.mark.parametrize("where", ["saved", "unrelated", "remote"])
@pytest.mark.parametrize(
    "raw", ["{", b"\xff", "[" * 1500 + "]" * 1500], ids=["invalid-json", "invalid-bytes", "deep"],
)
def test_unreadable_metadata_does_not_block_a_rewind(tmp_path, where, raw):
    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="陆明", items={"木盒": {}}, landmarks={"古桥": {}})
    with SessionLocal.begin() as db:
        kept = picture(db, tmp_path, game, "landmark", "古桥")
        bad = picture(db, tmp_path, game, "item", "旁物" if where == "unrelated" else "木盒")
        if where == "remote":
            db.get(Image, bad).storage_type = "oss"
    key = SavePointRepository().create_save_point(game, user, player)
    assert key
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql(
            "UPDATE images SET metadata_json=? WHERE image_id=?", (raw, bad)
        )
    assert "木盒" in confirm(game, user, key).items
    assert active(game) == ({kept, bad} if where == "unrelated" else {kept})
    assert [r["image_id"] for r in latest(game)["images"]] == [kept]


@pytest.mark.parametrize("reason", ["legacy", "empty", "missing", "reused", "wrong_name", "foreign"])
def test_nonrestorable_card_stays_blank_instead_of_showing_a_newer_namesake(tmp_path, reason):
    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="陆明", items={"木盒": {}})
    points = SavePointRepository()
    _, other = _create_owned_fixture(language="zh")
    with SessionLocal.begin() as db:
        unrelated = picture(db, tmp_path, other, "item", "木盒")
        old = None if reason == "empty" else picture(db, tmp_path, game, "item", "木盒")
    StateRepository().save_state(game, player)
    with SessionLocal.begin() as db:
        source = db.query(GameState).filter_by(game_id=game).one()
        key = source.state_id
        if old:
            previous = db.get(Image, old)
            previous.is_active = False
        if reason == "legacy":
            source.collection_images = None
        elif reason == "missing":
            (tmp_path / previous.storage_path).unlink()
        elif reason == "reused":
            db.delete(previous)
            db.flush()
            assert picture(db, tmp_path, game, "item", "木盒", image_id=old) == old
        elif reason == "wrong_name":
            previous.entity_name = "木箱"
        elif reason == "foreign":
            source.collection_images = {"version": 1, "images": [{
                "image_id": unrelated, "kind": "item", "name": "木盒",
                "fingerprint": StoredImage.capture(db.get(Image, unrelated)).fingerprint(),
            }]}
        picture(db, tmp_path, game, "item", "木盒")
    assert points.create_save_point(game, user, player)
    confirm(game, user, key)
    if reason == "legacy":
        # No timeline attestation means no permission to clear or promote an image.
        assert len(active(game)) == 1 and active(other) == {unrelated}
        assert latest(game) is None
        return
    assert not active(game)
    assert active(other) == {unrelated}
    assert latest(game) == {"version": 1, "images": []}


@pytest.mark.parametrize("missing", [False, True])
def test_selection_and_ready_slot_move_atomically_and_a_late_failure_keeps_the_old_head(tmp_path, missing):
    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="陆明")
    points = SavePointRepository()
    with SessionLocal.begin() as db:
        job = PortraitImageGenerationJob(game_id=game, user_id=user, request_json={}, status="succeeded")
        db.add(job)
        db.flush()
        batch = PortraitCandidateBatch(game_id=game, user_id=user, job_id=job.job_id, mode="initial")
        db.add(batch)
        db.flush()
        bid = batch.batch_id

        def portrait(db, index):
            return picture(
                db, tmp_path, game, "character", "陆明", "player_main",
                metadata_json={"batch_id": bid, "slot_index": index},
            )

        old = portrait(db, 0)
        sibling = portrait(db, 1)
        db.add(PortraitSelection(game_id=game, image_id=old, is_user_selected=True))
        for index, key in enumerate([old, sibling]):
            db.add(PortraitCandidateSlot(batch_id=bid, slot_index=index, image_id=key, status="ready"))
    first = points.create_save_point(game, user, player)
    assert first
    with SessionLocal.begin() as db:
        newer = portrait(db, 0)
        db.get(Image, old).is_active = False
        if missing:
            (tmp_path / db.get(Image, old).storage_path).unlink()
        db.get(PortraitSelection, game).image_id = newer
        db.get(PortraitCandidateSlot, (bid, 0)).image_id = newer
    assert points.create_save_point(game, user, player)
    source, payload = points.select_save_point(first, user)

    @contextmanager
    def reject_after_flush():
        raise RuntimeError("test rollback")
        yield

    candidate = PlayerState.from_dict(payload)
    assert not StateRepository().save_game_progress(
        game, candidate, restore=source, commit_guard=reject_after_flush()
    )
    assert not candidate.save_branch
    assert active(game) == {newer, sibling}
    with SessionLocal() as db:
        assert selected_portrait(db, game).image_id == newer
        assert db.get(PortraitCandidateSlot, (bid, 0)).image_id == newer
    confirm(game, user, first)
    restored = latest(game)
    with SessionLocal() as db:
        assert db.get(PortraitCandidateSlot, (bid, 1)).image_id == sibling
        assert not db.get(Image, newer).is_active
        if missing:
            assert selected_portrait(db, game) is None and db.get(PortraitSelection, game) is None
            assert restored == {"version": 1, "images": []}
        else:
            assert selected_portrait(db, game).image_id == old
            assert db.get(PortraitSelection, game).is_user_selected
            assert db.get(PortraitCandidateSlot, (bid, 0)).image_id == old
            assert [row["image_id"] for row in restored["images"]] == [old]


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown", ["legacy", "item", "player", "damaged_name"])
async def test_unknown_time_never_binds_the_future_card_or_erases_its_file(tmp_path, unknown):
    from src.api.deps import create_token

    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="陆明", items={"木盒": {}}, landmarks={"古桥": {}})
    points = SavePointRepository()
    with SessionLocal.begin() as db:
        bridge = picture(db, tmp_path, game, "location", "古桥", "landmark_古桥")
        box = picture(db, tmp_path, game, "item", "木盒", "item_木盒")
        hero = picture(db, tmp_path, game, "character", "陆明", "player_main", is_primary=True)
        db.add(PortraitSelection(game_id=game, image_id=hero, is_user_selected=True))
        if unknown != "legacy":
            key = hero if unknown == "player" else box
            field = "entity_name" if unknown == "damaged_name" else "created_at"
            db.connection().exec_driver_sql(
                f"UPDATE images SET {field}=CAST(X'FF' AS TEXT) WHERE image_id=?", (key,)
            )
    point = points.create_save_point(game, user, player)
    assert point
    with SessionLocal.begin() as db:
        if unknown == "legacy":
            db.get(GameState, point).collection_images = None
        db.query(Image).filter_by(game_id=game).update({"is_active": False})
        later = picture(db, tmp_path, game, "item", "木盒", "item_木盒")
        newer = picture(db, tmp_path, game, "character", "陆明", "player_main", is_primary=True)
        db.get(PortraitSelection, game).image_id = newer
        paths = [Path(db.get(Image, i).storage_path) for i in (later, newer)]
    assert points.create_save_point(game, user, player)
    unknown_hero = unknown in ("legacy", "player")
    unknown_box = unknown in ("legacy", "item", "damaged_name")
    restored = confirm(game, user, point)
    assert active(game) == (
        {newer if unknown_hero else hero, later if unknown_box else box}
        | (set() if unknown == "legacy" else {bridge})
    )
    with SessionLocal() as db:
        assert db.get(PortraitSelection, game).image_id == (newer if unknown_hero else hero)
    assert all(path.is_file() for path in paths)
    again = points.create_save_point(game, user, restored)
    assert again
    source, _ = points.select_save_point(again, user)
    assert source.knows_collection_card("player", "陆明") == (not unknown_hero)
    assert source.knows_collection_card("item", "木盒") == (not unknown_box)
    assert not {later, newer}.intersection(r.image_id for r in source.images or ())
    headers = {"Authorization": f"Bearer {create_token(user)}", "X-Story-Source-Branch": restored.save_branch}
    try:
        async with receipts.asgi(headers) as client:
            for suffix in ("", "/details"):
                response = await client.get(f"/api/collection/{game}{suffix}")
                assert response.status_code == 200
                panel = response.json()
                assert bool(panel["items"][0]["image_url"]) == (not unknown_box)
                assert bool(panel["characters"][0]["image_url"]) == (not unknown_hero)
                assert bool(panel["landmarks"][0]["image_url"]) == (unknown != "legacy")
            portrait = await client.get(f"/api/images/character/selection?game_id={game}")
            assert portrait.status_code == 200
            assert portrait.json() == (None if unknown_hero else {"game_id": game, "image_id": hero})
            # loadPlayerImages falls back to the first gallery portrait when
            # there is no selection. Verify that path independently as well.
            gallery = await client.get(f"/api/images/game/{game}?image_type=character")
            assert gallery.status_code == 200
            assert {row["image_id"] for row in gallery.json()["images"]} == (set() if unknown_hero else {hero})
    finally:
        session_store.remove(game, user)


@pytest.mark.parametrize("legacy", [False, True])
def test_an_unidentifiable_player_cannot_adopt_a_future_selection_on_the_next_save(tmp_path, legacy):
    user, game = _create_owned_fixture(language="zh")
    points = SavePointRepository()
    with SessionLocal.begin() as db:
        db.get(Game, game).initial_state = {}
    point = points.create_save_point(game, user, PlayerState(player_name=""))
    assert point
    with SessionLocal.begin() as db:
        if legacy:
            db.get(GameState, point).collection_images = None
        later = picture(db, tmp_path, game, "character", "陆明", "player_main", is_primary=True)
        db.add(PortraitSelection(game_id=game, image_id=later, is_user_selected=True))
    assert points.create_save_point(game, user, PlayerState(player_name="陆明"))
    current = confirm(game, user, point)
    assert active(game) == {later}
    assert points.create_save_point(game, user, current)
    with SessionLocal() as db:
        assert db.get(PortraitSelection, game).image_id == later
        assert selected_portrait(db, game) is None
    assert latest(game) is None


@pytest.mark.asyncio
async def test_verified_old_npc_keeps_its_role_when_a_later_player_has_the_same_name(tmp_path):
    from src.api.deps import create_token

    user, game = _create_owned_fixture(language="zh")
    points = SavePointRepository()
    current = PlayerState(player_name="陆明", characters={"友人": {"name": "友人"}})
    with SessionLocal.begin() as db:
        npc = picture(db, tmp_path, game, "character", "友人")
    point = points.create_save_point(game, user, current)
    assert point
    assert [ref["image_id"] for ref in latest(game)["images"]] == [npc]
    with SessionLocal.begin() as db:
        db.get(Image, npc).is_active = False
        later = picture(db, tmp_path, game, "character", "友人", "player_main", is_primary=True)
        db.add(PortraitSelection(game_id=game, image_id=later, is_user_selected=True))
    assert points.create_save_point(game, user, PlayerState(player_name="友人"))
    confirm(game, user, point)
    assert active(game) == {npc}
    assert [ref["image_id"] for ref in latest(game)["images"]] == [npc]
    with SessionLocal() as db:
        assert selected_portrait(db, game) is None
    async with receipts.asgi({"Authorization": f"Bearer {create_token(user)}"}) as client:
        result = await client.get(f"/api/images/game/{game}?image_type=character")
        assert result.status_code == 200
        images = result.json()["images"]
        assert [row["image_id"] for row in images] == [npc]
        assert all(row.get("entity_key") not in (None, "", "player_main") for row in images)
    with SessionLocal() as db:
        assert db.get(Image, npc).entity_key is None


def test_confirm_failure_rolls_back_art_selection_and_the_story_in_one_transaction(tmp_path):
    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="陆明")
    points = SavePointRepository()
    with SessionLocal.begin() as db:
        earlier = picture(db, tmp_path, game, "character", "陆明", "player_main", is_primary=True)
        db.add(PortraitSelection(game_id=game, image_id=earlier, is_user_selected=True))
    point = points.create_save_point(game, user, player)
    assert point
    with SessionLocal.begin() as db:
        db.get(Image, earlier).is_active = False
        later = picture(db, tmp_path, game, "character", "陆明", "player_main", is_primary=True)
        db.get(PortraitSelection, game).image_id = later
    head = points.create_save_point(game, user, player)
    assert head
    preview = open_preview(point, user)
    try:
        with SessionLocal.begin() as db:
            db.connection().exec_driver_sql(
                "CREATE TRIGGER reject_story BEFORE INSERT ON game_states "
                f"WHEN NEW.game_id={int(game)} BEGIN SELECT RAISE(ABORT, 'story write failed'); END"
            )
        try:
            assert not confirm_preview(get_game_db(), game, user, preview.preview.etag)
        finally:
            with SessionLocal.begin() as db:
                db.connection().exec_driver_sql("DROP TRIGGER reject_story")
        assert active(game) == {later}
        with SessionLocal() as db:
            assert selected_portrait(db, game).image_id == later
            assert db.query(GameState).filter_by(game_id=game).order_by(
                GameState.state_id.desc()
            ).first().state_id == head
        assert not preview.game_loop.get_state().save_branch
        assert confirm_preview(get_game_db(), game, user, preview.preview.etag)
        assert active(game) == {earlier}
    finally:
        session_store.remove(game, user)
        preview.game_loop.shutdown()
        preview.game_loop.ai_generator.ai_client.client.close()


@pytest.mark.parametrize("kind,name", [
    ("character", "陆明"), ("character", "友人"), ("item", "木盒"), ("landmark", "古桥"),
])
@pytest.mark.parametrize("case", ["jpeg", "truncated_scan", "png_checksum", "png_stream"])
def test_rewind_requires_usable_pixels_and_a_valid_container(kind, name, case):
    import zlib
    from PIL import Image as Photo
    from src.services.image_storage import ImageStorageService

    with receipts.reader() as (game, user, _):
        player = session_store.get(game, user).game_loop.get_state()
        player.items["纸鸢"] = {"name": "纸鸢"}
        kept = receipts.seed_image(game, "item", "纸鸢")
        candidate = receipts.seed_image(game, kind, name)
        with SessionLocal.begin() as db:
            image = db.get(Image, candidate)
            if name == "陆明":
                image.entity_key = "player_main"
                image.is_primary = True
                db.add(PortraitSelection(game_id=game, image_id=candidate, is_user_selected=True))
            path = ImageStorageService().get_full_path(image.storage_path)
        points = SavePointRepository()
        key = points.create_save_point(game, user, player)
        assert key and {r["image_id"] for r in latest(game)["images"]} == {kept, candidate}
        with SessionLocal.begin() as db:
            db.get(Image, candidate).is_active = False
            db.get(Image, kept).is_active = False
        assert points.create_save_point(game, user, player)
        if case == "truncated_scan":
            data = path.read_bytes()
            scan = data.index(b"\xff\xda") + 2
            path.write_bytes(data[:scan + int.from_bytes(data[scan:scan + 2], "big")])
        elif case.startswith("png_"):
            data = bytearray(_LOCAL_E2E_IMAGE_BYTES)
            chunk = data.index(b"IDAT")
            end = chunk + 4 + int.from_bytes(data[chunk - 4:chunk], "big")
            if case == "png_checksum":
                data[end] ^= 1
            else:
                data[chunk + 4] ^= 1
                data[end:end + 4] = zlib.crc32(data[chunk:end]).to_bytes(4, "big")
            path.write_bytes(data)
        if case in {"truncated_scan", "png_stream"}:
            with Photo.open(path) as photo:
                photo.verify()
            with pytest.raises(OSError), Photo.open(path) as photo:
                photo.load()
        restored = confirm(game, user, key)
        assert restored.player_name == "陆明"
        expected = {kept, candidate} if case == "jpeg" else {kept}
        assert active(game) == expected
        assert {r["image_id"] for r in latest(game)["images"]} == expected
        if name == "陆明":
            with SessionLocal() as db:
                choice = selected_portrait(db, game)
                assert (choice.image_id if choice else None) == (candidate if case == "jpeg" else None)


def test_rewind_rechecks_exact_bytes_after_preflight(tmp_path):
    from src.utils.image_compressor import compress_image

    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="陆明", items={"木盒": {}}, landmarks={"古桥": {}})
    with SessionLocal.begin() as db:
        kept = picture(db, tmp_path, game, "landmark", "古桥")
        candidate = picture(db, tmp_path, game, "item", "木盒")
        path = Path(db.get(Image, candidate).storage_path)
    points = SavePointRepository()
    key = points.create_save_point(game, user, player)
    assert key
    with SessionLocal.begin() as db:
        db.get(Image, candidate).is_active = False
    assert points.create_save_point(game, user, player)
    source, payload = points.select_save_point(key, user)

    def replace_file(db):
        assert db.in_transaction()
        path.write_bytes(compress_image(_LOCAL_E2E_IMAGE_BYTES))
        return True

    assert StateRepository().save_game_progress(
        game, PlayerState.from_dict(payload), restore=source, snapshot_guard=replace_file,
    )
    assert active(game) == {kept}
    assert {r["image_id"] for r in latest(game)["images"]} == {kept}


def test_rewind_skips_an_unreadable_image_type_before_decoding(tmp_path):
    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="陆明", items={"木盒": {}}, landmarks={"古桥": {}})
    with SessionLocal.begin() as db:
        kept = picture(db, tmp_path, game, "landmark", "古桥")
        removed = picture(db, tmp_path, game, "item", "木盒")
    key = SavePointRepository().create_save_point(game, user, player)
    assert key
    with SessionLocal.begin() as db:
        db.connection().exec_driver_sql(
            "UPDATE images SET is_active=0, image_type=CAST(X'FF' AS TEXT) WHERE image_id=?", (removed,),
        )
    assert "木盒" in confirm(game, user, key).items
    assert active(game) == {kept}
    assert [r["image_id"] for r in latest(game)["images"]] == [kept]


def _switched_branch_portrait(tmp_path):
    from src.database.collection_snapshot import record_publication
    from src.services.portrait_selection import select_portrait

    user, game = _create_owned_fixture(language="zh")
    player = PlayerState(player_name="陆明")
    with SessionLocal.begin() as db:
        old = picture(db, tmp_path, game, "character", "陆明", "player_main", is_primary=True)
        db.add(PortraitSelection(game_id=game, image_id=old, is_user_selected=True))
    point = SavePointRepository().create_save_point(game, user, player)
    state = confirm(game, user, point)
    with SessionLocal() as db:
        new = picture(db, tmp_path, game, "character", "陆明", "player_main")
        record_publication(db.get(Image, new), state.save_branch)
        db.commit()
        assert select_portrait(db, game, new).image_id == new
    return user, game, state, old, new, point


def _branch_gallery(game):
    from src.services.portrait_selection import rewound_character_gallery

    with SessionLocal() as db:
        return {image.image_id for image in rewound_character_gallery(db, game)}, selected_portrait(db, game).image_id


@pytest.mark.parametrize("write", ["progress", "manual", "automatic"])
def test_branch_gallery_keeps_the_old_choice_without_adding_it_to_the_rewind(write, tmp_path):
    from src.database.collection_snapshot import decode_collection_images, encoded_collection_images
    from src.services.portrait_selection import select_portrait

    user, game, state, old, new, origin = _switched_branch_portrait(tmp_path)
    expected = ({old, new}, new)
    assert _branch_gallery(game) == expected
    points = SavePointRepository()
    first = points.select_save_point(origin, user)[0]
    for _ in range(2):
        if write == "manual":
            assert points.create_save_point(game, user, state)
        elif write == "automatic":
            get_game_db().save_state(game, state)
        else:
            assert get_game_db().save_game_progress(game, state)
        assert _branch_gallery(game) == expected
        state = PlayerState.from_dict(get_game_db().load_saved_game(game, user))
        with SessionLocal() as db:
            raw = db.query(encoded_collection_images(db)).filter(
                GameState.game_id == game,
            ).order_by(GameState.state_id.desc()).first()[0]
            # Cleanup and legacy readers still see a single bound image.
            assert [ref.image_id for ref in decode_collection_images(raw)] == [new]
            assert not db.get(Image, old).metadata_json
    assert points.select_save_point(origin, user)[0].digest == first.digest
    point = points.create_save_point(game, user, state)
    assert [ref.image_id for ref in points.select_save_point(point, user)[0].images] == [new]
    with SessionLocal() as db:
        assert select_portrait(db, game, old).image_id == old
    assert _branch_gallery(game) == ({old, new}, old)
    assert get_game_db().save_game_progress(game, state)
    assert _branch_gallery(game) == ({old, new}, old)
    second = confirm(game, user, point)
    assert second.save_branch != state.save_branch
    assert _branch_gallery(game) == ({new}, new) and active(game) == {new}


@pytest.mark.parametrize("change", ["retire", "replace", "metadata"])
def test_branch_gallery_never_carries_a_revoked_or_replaced_identity(change, tmp_path):
    from sqlalchemy import text

    user, game, state, old, new, _ = _switched_branch_portrait(tmp_path)
    assert get_game_db().save_game_progress(game, state)
    assert _branch_gallery(game) == ({old, new}, new)
    with SessionLocal.begin() as db:
        image = db.get(Image, old)
        if change == "retire":
            image.is_active = False
        elif change == "replace":
            image.version += 1
        else:
            db.execute(text("UPDATE images SET metadata_json='{' WHERE image_id=:pk"), {"pk": old})
    assert _branch_gallery(game) == ({new}, new)
    assert get_game_db().save_game_progress(game, state)
    # A later row resembling the original cannot recover a discarded permission.
    with SessionLocal.begin() as db:
        db.execute(text("UPDATE images SET metadata_json=NULL, version=1, is_active=1 WHERE image_id=:pk"), {"pk": old})
    assert _branch_gallery(game) == ({new}, new)


def test_branch_gallery_rolls_back_with_the_story_and_never_pins_a_retired_file(tmp_path):
    from src.services.image.ownership import snapshot_image_ids
    from src.services.image_storage import ImageStorageService

    user, game, state, old, new, point = _switched_branch_portrait(tmp_path)
    repo = StateRepository()
    repo.AUTO_SNAPSHOT_KEEP_COUNT = 1
    before = latest(game)

    @contextmanager
    def reject():
        raise RuntimeError("cancelled after flush")
        yield

    assert not repo.save_game_progress(game, state, commit_guard=reject())
    assert latest(game) == before
    assert _branch_gallery(game) == ({old, new}, new)
    assert repo.save_game_progress(game, state)
    assert SavePointRepository().delete_save_point(point, user)
    assert _branch_gallery(game) == ({old, new}, new)

    storage = ImageStorageService("local", tmp_path)
    with SessionLocal.begin() as db:
        row = db.get(Image, old)
        old_ref, new_ref = StoredImage.capture(row), StoredImage.capture(db.get(Image, new))
        assert snapshot_image_ids(db, game, [old_ref, new_ref]) == {new}
        assert not old_ref.can_remove_file(db, storage)
        row.is_active = False
        db.flush()
        assert old_ref.can_remove_file(db, storage)
    assert _branch_gallery(game) == ({new}, new)


@pytest.mark.parametrize(
    "damage", ["branch", "selection", "identity", "name", "proof", "invalid_branch", "text_marker", "integer_marker"],
)
def test_branch_gallery_permission_cannot_be_reused_for_a_different_source(damage, tmp_path):
    from copy import deepcopy

    from sqlalchemy.orm.attributes import flag_modified

    from src.database.collection_snapshot import branch_visibility

    _, game, state, old, new, _ = _switched_branch_portrait(tmp_path)
    assert get_game_db().save_game_progress(game, state)
    assert _branch_gallery(game) == ({old, new}, new)
    with SessionLocal.begin() as db:
        head = db.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
        manifest = deepcopy(head.collection_images)
        if damage in ("branch", "invalid_branch"):
            head.state_json = {**head.state_json, "save_branch": uuid4().hex if damage == "branch" else 42}
        elif damage in ("text_marker", "integer_marker"):
            head.state_json = {**head.state_json, "_collection_rewind": "false" if damage == "text_marker" else 1}
        elif damage == "selection":
            manifest["images"][0]["fingerprint"] = "0" * 64
        elif damage == "identity":
            manifest["images"][0]["image_id"] = new + 1
        elif damage == "name":
            db.get(Image, old).entity_name = manifest["images"][0]["name"] = "另一人"
        else:
            manifest["portrait_gallery"]["proof"] = None
        head.collection_images = manifest
        flag_modified(head, "state_json")  # JSON true and 1 compare equal in Python.
    with SessionLocal() as db:
        assert not branch_visibility(db, game).permits("player", db.get(Image, old), for_gallery=True)


def test_branch_gallery_does_not_select_the_old_primary_when_the_current_image_is_deleted(tmp_path):
    from src.services.image.collection_keys import visible_card_images
    from src.services.portrait_selection import is_selectable_candidate, scene_portrait, selected_portrait_id

    user, game, state, old, new, _ = _switched_branch_portrait(tmp_path)
    assert get_game_db().save_game_progress(game, state)
    with SessionLocal.begin() as db:
        db.get(Image, new).is_active = False
    with SessionLocal() as db:
        assert db.get(PortraitSelection, game).image_id == new
        assert is_selectable_candidate(db, game, old)
        assert selected_portrait_id(db, game) is None and selected_portrait(db, game) is None
        assert scene_portrait(db, game, old) is None
        assert not list(visible_card_images(db, game, player_name="陆明", branch=state.save_branch))
    point = SavePointRepository().create_save_point(game, user, state)
    assert latest(game)["images"] == []
    with SessionLocal() as db:
        assert is_selectable_candidate(db, game, old)
    confirm(game, user, point)
    with SessionLocal() as db:
        assert not is_selectable_candidate(db, game, old)
        assert selected_portrait_id(db, game) is None


def test_branch_gallery_label_is_read_only_and_disappears_after_explicit_selection(tmp_path):
    from src.services.portrait_selection import rewound_character_gallery, select_portrait

    _, game, state, old, new, _ = _switched_branch_portrait(tmp_path)
    assert get_game_db().save_game_progress(game, state)
    with SessionLocal() as db:
        gallery = {row.image_id: row.entity_key for row in rewound_character_gallery(db, game)}
        assert gallery == {old: "player_gallery", new: "player_main"}
        assert db.get(Image, old).entity_key == "player_main"
        assert select_portrait(db, game, old).image_id == old
        gallery = {row.image_id: row.entity_key for row in rewound_character_gallery(db, game)}
        assert gallery[old] == "player_main"


def saved_gallery_portrait(tmp_path, kind, *, before_switch=False):
    from src.database.collection_snapshot import record_publication
    from src.services.portrait_selection import select_portrait

    user, game = _create_owned_fixture(language="zh")
    with SessionLocal.begin() as db:
        old = picture(db, tmp_path, game, "character", "陆明",
                      None if kind == "keyless" else "player_main", is_primary=True)
        if kind == "retired":
            job = PortraitImageGenerationJob(
                game_id=game, user_id=user, image_id=old, status="succeeded",
                request_json={"operation": "candidate_batch", "origin_revision": None},
            )
            db.add(job)
            db.flush()
            batch = PortraitCandidateBatch(game_id=game, user_id=user, job_id=job.job_id, mode="initial")
            db.add(batch)
            db.flush()
            db.get(Image, old).metadata_json = {"batch_id": batch.batch_id, "slot_index": 0}
            db.add(PortraitCandidateSlot(batch_id=batch.batch_id, slot_index=0, image_id=old, status="ready"))
    if kind != "keyless":
        with SessionLocal() as db:
            assert select_portrait(db, game, old).image_id == old
    point = SavePointRepository().create_save_point(game, user, PlayerState(player_name="陆明"))
    state = confirm(game, user, point)
    if before_switch:
        return user, game, state, old, None, point
    with SessionLocal.begin() as db:
        new = picture(db, tmp_path, game, "character", "陆明", "player_main")
        record_publication(db.get(Image, new), state.save_branch)
    with SessionLocal() as db:
        assert select_portrait(db, game, new).image_id == new
    return user, game, state, old, new, point


@pytest.mark.parametrize("kind", ["keyless", "retired", "single"])
async def test_rewound_gallery_distinguishes_view_only_and_selectable_portraits(tmp_path, kind):
    from src.api.routers.images import get_game_images, put_portrait_selection
    from src.api.schemas import SelectPortraitRequest
    from src.services.portrait_selection import scene_portrait

    user, game, state, old, new, _ = saved_gallery_portrait(tmp_path, kind)
    assert get_game_db().save_game_progress(game, state)
    with SessionLocal() as db:
        entries = (await get_game_images(game, "character", db, user)).images
        gallery = {row.image_id: row.entity_key for row in entries}
        assert gallery == {
            old: "player_gallery" if kind == "single" else "player_gallery_view_only", new: "player_main",
        }
        assert not db.dirty
        assert scene_portrait(db, game, old).image_id == new
        request = SelectPortraitRequest(game_id=game, image_id=old)
        if kind == "single":
            assert put_portrait_selection(request, db, user).image_id == old
        else:
            with pytest.raises(HTTPException) as exc:
                put_portrait_selection(request, db, user)
            assert exc.value.status_code == 422
    with SessionLocal() as db:
        assert db.get(Image, old).entity_key == (None if kind == "keyless" else "player_main")
        assert selected_portrait(db, game).image_id == (old if kind == "single" else new)


@pytest.mark.parametrize("kind", ["keyless", "retired", "single"])
@pytest.mark.parametrize("before_switch", [True, False])
async def test_restored_portrait_prerequisites_apply_even_before_next_save(tmp_path, kind, before_switch):
    from src.api.routers.images import get_game_images, put_portrait_selection
    from src.api.schemas import SelectPortraitRequest
    from src.services.portrait_selection import scene_portrait

    user, game, state, old, new, _ = saved_gallery_portrait(tmp_path, kind, before_switch=before_switch)
    before = latest(game)
    readonly = kind == "keyless" or (kind == "retired" and not before_switch)
    with SessionLocal() as db:
        entries = (await get_game_images(game, "character", db, user)).images
        by_id = {row.image_id: row.entity_key for row in entries}
        assert by_id[old] == ("player_gallery_view_only" if readonly else "player_main")
        current = scene_portrait(db, game, old)
        if kind == "keyless" and before_switch:
            assert current is None
        else:
            assert current.image_id == (old if before_switch else new)
        if readonly:
            with pytest.raises(HTTPException) as exc:
                put_portrait_selection(SelectPortraitRequest(game_id=game, image_id=old), db, user)
            assert exc.value.status_code == 422
        else:
            assert put_portrait_selection(SelectPortraitRequest(game_id=game, image_id=old), db, user).image_id == old
    assert latest(game) == before


def add_old_portrait_batch(db, game, user):
    job = PortraitImageGenerationJob(
        game_id=game, user_id=user, status="succeeded", request_json={"operation": "candidate_batch"},
    )
    db.add(job)
    db.flush()
    db.add(PortraitCandidateBatch(game_id=game, user_id=user, job_id=job.job_id, mode="initial"))
    return job


@pytest.mark.parametrize("kind", ["single", "retired"])
@pytest.mark.parametrize("damage", ["date", "json", "text", "list", "invalid_bytes"])
async def test_corrupt_historical_batch_cannot_hide_unrelated_art(tmp_path, kind, damage):
    from src.api.routers.images import get_game_images, put_portrait_selection
    from src.api.schemas import SelectPortraitRequest

    user, game, state, old, new, _ = saved_gallery_portrait(tmp_path, kind)
    assert get_game_db().save_game_progress(game, state)
    with SessionLocal.begin() as db:
        job = (
            db.query(PortraitImageGenerationJob).filter_by(game_id=game).one()
            if kind == "retired" else add_old_portrait_batch(db, game, user)
        )
        if damage == "date":
            db.connection().exec_driver_sql(
                "UPDATE portrait_image_generation_jobs SET created_at=? WHERE job_id=?", ("?", job.job_id),
            )
        elif damage in ("json", "invalid_bytes"):
            db.connection().exec_driver_sql(
                "UPDATE portrait_image_generation_jobs SET request_json=? WHERE job_id=?",
                ("{" if damage == "json" else b"\xff", job.job_id),
            )
        else:
            job.request_json = ["old"] if damage == "list" else "old"
    with SessionLocal() as db:
        entries = (await get_game_images(game, "character", db, user)).images
        by_id = {row.image_id: row.entity_key for row in entries}
        assert by_id[new] == "player_main"
        assert by_id[old] == ("player_gallery" if kind == "single" else "player_gallery_view_only")
        request = SelectPortraitRequest(game_id=game, image_id=old)
        if kind == "single":
            assert put_portrait_selection(request, db, user).image_id == old
        else:
            with pytest.raises(HTTPException) as exc:
                put_portrait_selection(request, db, user)
            assert exc.value.status_code == 422


@pytest.mark.parametrize("kind", ["single", "retired"])
def test_rewound_gallery_query_count_is_bound_independently_of_old_batches(tmp_path, kind):
    from sqlalchemy import event
    from src.services.portrait_selection import rewound_character_gallery

    user, game, state, old, new, _ = saved_gallery_portrait(tmp_path, kind)
    assert get_game_db().save_game_progress(game, state)

    def list_gallery():
        statements = []

        def count(*args):
            statements.append(1)

        with SessionLocal() as db:
            connection = db.connection()
            event.listen(connection, "before_cursor_execute", count)
            try:
                labels = {row.image_id: row.entity_key for row in rewound_character_gallery(db, game)}
            finally:
                event.remove(connection, "before_cursor_execute", count)
            assert set(labels) == {old, new}
        return len(statements)

    before = list_gallery()
    with SessionLocal.begin() as db:
        for _ in range(20):
            add_old_portrait_batch(db, game, user)
    assert list_gallery() == before


@pytest.mark.parametrize("damage", [
    "branch", "origin", "context", "boolean", "missing", "broken", "date", "shape", "valid", "other_branch",
])
async def test_damaged_newest_portrait_job_cannot_promote_an_older_batch(tmp_path, damage):
    from src.api.routers.images import get_candidates, get_game_images, put_portrait_selection
    from src.api.schemas import SelectPortraitRequest
    from src.database.collection_snapshot import record_publication

    user, game, state, current, _, _ = saved_gallery_portrait(tmp_path, "retired", before_switch=True)
    with SessionLocal.begin() as db:
        ids = []
        for _ in range(2):
            job = add_old_portrait_batch(db, game, user)
            job.request_json = {"save_branch": state.save_branch, "origin_revision": None}
            db.flush()
            batch = db.query(PortraitCandidateBatch).filter_by(job_id=job.job_id).one()
            key = picture(db, tmp_path, game, "character", "陆明", "player_main",
                          metadata_json={"batch_id": batch.batch_id, "slot_index": 0})
            ids.append(key)
            record_publication(db.get(Image, key), state.save_branch)
            db.add(PortraitCandidateSlot(batch_id=batch.batch_id, slot_index=0, image_id=key, status="ready"))
        changes = {
            "branch": {"save_branch": []}, "origin": {"origin_revision": ["bad"]},
            "boolean": {"origin_revision": False}, "context": {"extra_context": {"origin_revision": {}}},
            "other_branch": {"save_branch": "other"},
        }
        if damage in changes:
            job.request_json = {**job.request_json, **changes[damage]}
        elif damage == "shape":
            job.request_json = ["bad"]
        elif damage == "missing":
            db.delete(job)
        elif damage in {"broken", "date"}:
            column = "request_json" if damage == "broken" else "created_at"
            db.connection().exec_driver_sql(
                f"UPDATE portrait_image_generation_jobs SET {column}=? WHERE job_id=?", (b"\xff", job.job_id),
            )

    with SessionLocal() as db:
        images = (await get_game_images(game, "character", db, user)).images
        labels = {row.image_id: row.entity_key for row in images}
        assert labels[current] == "player_main"
        assert {key for key in ids if labels[key] == "player_main"} == (
            {ids[1]} if damage == "valid" else {ids[0]} if damage == "other_branch" else set()
        )
        assert (get_candidates(game, db, user) is not None) == (damage == "valid")
        confirm = SelectPortraitRequest(game_id=game, image_id=current)
        assert put_portrait_selection(confirm, db, user).image_id == current
        for key in ids:
            if labels[key] != "player_main":
                with pytest.raises(HTTPException) as exc:
                    put_portrait_selection(SelectPortraitRequest(game_id=game, image_id=key), db, user)
                assert exc.value.status_code == 422
        assert selected_portrait(db, game).image_id == current

    from src.services.portrait_image_jobs import PortraitImageJobService
    with SessionLocal() as db:
        task, reused = PortraitImageJobService(db).enqueue(user, {
            "game_id": game, "operation": "regenerate", "source_image_id": current,
        })
        assert not reused and task.request_json["source_batch_id"] == db.get(Image, current).metadata_json["batch_id"]

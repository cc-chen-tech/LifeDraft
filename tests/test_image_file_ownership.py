"""Exercise the actual post-commit cleanup with independent image and scene rows."""

import pytest

from src.database.models import Game, Image, SceneImage
from src.services.image.ownership import StoredImage
from src.services.image_service import ImageService
from src.services.image_storage import ImageStorageService

pytestmark = pytest.mark.integration


def picture(path, *, game=1, active=False, storage_type="local"):
    return Image(
        game_id=game,
        image_type="character",
        entity_key="character_柳明",
        entity_name="柳明",
        storage_type=storage_type,
        storage_path=str(path),
        prompt_text="portrait",
        is_active=active,
    )


@pytest.fixture
def images(db_session, tmp_path):
    storage = ImageStorageService("local", tmp_path / "pictures")
    db_session.add_all([Game(game_id=1), Game(game_id=2)])
    db_session.commit()
    return ImageService(db_session, storage_service=storage)


@pytest.mark.parametrize("old_absolute", [True, False])
@pytest.mark.parametrize("other", ["portrait", "scene", "none"])
@pytest.mark.parametrize("deleted", [True, False])
def test_delete_and_redraw_keep_shared_underlying_file(images, old_absolute, other, deleted):
    relative = "1/character/old.png"
    path = images.storage_service.get_full_path(relative)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"old image")
    target, alias = (path, relative) if old_absolute else (relative, path)
    old = picture(target)
    db = images.db
    db.add(old)
    if other == "portrait":
        db.add(picture(alias, game=2, active=True))
    elif other == "scene":
        db.add(
            SceneImage(
                game_id=2,
                round_number=1,
                storage_path=str(alias),
                scene_description="scene",
                final_prompt="scene",
            )
        )
    db.commit()
    previous = StoredImage.capture(old)
    if deleted:
        db.delete(old)
        db.commit()
    images.delete_image_files([previous])
    if other == "none":
        assert not path.exists()
    else:
        assert path.read_bytes() == b"old image"


@pytest.mark.parametrize("mode", ["absolute", "traversal", "directory_link", "file_link"])
def test_uncertain_or_external_local_path_is_not_owned(images, tmp_path, mode):
    root = images.storage_service.local_path
    original = tmp_path / "preserve.png"
    original.write_bytes(b"private")
    if mode == "directory_link":
        (root / "link").symlink_to(tmp_path, target_is_directory=True)
        target = "link/preserve.png"
    elif mode == "file_link":
        (root / "link.png").symlink_to(original)
        target = "link.png"
    else:
        target = original if mode == "absolute" else "../preserve.png"
    old = picture(target)
    images.db.add(old)
    images.db.commit()
    images.delete_image_files([StoredImage.capture(old)])
    assert original.read_bytes() == b"private"
    assert images.storage_service.get_full_path(str(target)).exists()


@pytest.mark.parametrize("old_qualified", [False, True])
@pytest.mark.parametrize("other_kind", ["portrait", "scene"])
def test_same_oss_object_with_and_without_bucket_qualifier(
    db_session, old_qualified, other_kind, monkeypatch
):
    from config.settings import settings

    monkeypatch.setattr(settings, "OSS_BUCKET_NAME", "pictures")
    storage = ImageStorageService("oss")
    db_session.add_all([Game(game_id=1), Game(game_id=2)])
    db_session.commit()
    qualified, key = "oss://pictures/1/character/old.png", "1/character/old.png"
    target, alias = (qualified, key) if old_qualified else (key, qualified)
    old = picture(target, storage_type="oss")
    db_session.add(old)
    db_session.commit()
    asset = StoredImage.capture(old)
    assert asset.can_remove_file(db_session, storage)
    # The client always fetches by key in the configured bucket, even for
    # an image row that still names the previous deployment's bucket.
    if other_kind == "scene":
        other = SceneImage(
            game_id=2, round_number=1, storage_path="oss://previous/" + key,
            storage_type="oss", scene_description="scene", final_prompt="scene",
        )
    else:
        other = picture("oss://previous/" + key, game=2, active=True, storage_type="oss")
    db_session.add(other)
    db_session.commit()
    assert not asset.can_remove_file(db_session, storage)
    other.storage_path = "oss://previous/other/" + key
    db_session.commit()
    assert asset.can_remove_file(db_session, storage)
    db_session.add(picture(alias, game=2, active=True, storage_type="oss"))
    db_session.commit()
    assert not asset.can_remove_file(db_session, storage)
    assert not StoredImage.capture(
        picture("oss://other/1/character/old.png", storage_type="oss")
    ).can_remove_file(db_session, storage)


@pytest.mark.parametrize("kind", ["scene", "portrait"])
@pytest.mark.parametrize("deleted", [False, True])
@pytest.mark.parametrize("format_", ["old_root", "dots", "double_slash", "different"])
def test_migrated_root_and_equivalent_paths_are_still_references(
    images, kind, deleted, format_
):
    relative = "1/character/a_%_b.png"
    storage = images.storage_service
    path = storage.get_full_path(relative)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"story")
    paths = {
        "old_root": "/old/install/data/images/" + relative,
        "dots": "1/./character/a_%_b.png",
        "double_slash": "1//character/a_%_b.png",
        "different": "/old/install/data/images/1/character/aXYZb.png",
    }
    alias = paths[format_]
    if format_ == "old_root":
        assert storage.get_image_url(alias, "local") == storage.get_image_url(relative, "local")
    db = images.db
    old = picture(relative)
    db.add(old)
    if kind == "portrait":
        db.add(picture(alias, game=2, active=True))
    else:
        db.add(
            SceneImage(
                game_id=2,
                round_number=1,
                storage_path=alias,
                scene_description="scene",
                final_prompt="scene",
            )
        )
    db.commit()
    asset = StoredImage.capture(old)
    if deleted:
        db.delete(old)
        db.commit()
    images.delete_image_files([asset])
    assert path.exists() == (format_ != "different")

"""Immutable identities for images crossing provider calls or database commits."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import errno
import hashlib
import json
import logging
import os
import sqlite3
import stat
import tempfile
from pathlib import Path
from typing import Iterable, NamedTuple, Optional, cast

from sqlalchemy import literal, or_, select
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from src.database.collection_snapshot import decode_collection_images, encoded_collection_images
from src.database.models import Game, GameState, Image, PortraitCandidateSlot, PortraitSelection, SceneImage
from src.database.state_repository import StateRepository
from src.services.image import ImageServiceError
from src.services.image_storage import ImageStorageService


logger = logging.getLogger(__name__)


def lock_image_game(db: Session, game_id: int) -> bool:
    # Share the scene publication lock. A regular ORM update would also
    # change games.updated_at and move this save to the top of the list.
    return StateRepository._lock_game_for_projection_merge(db, game_id) is not None


class ImageWriteConflict(ImageServiceError):
    """The requested portrait or its game changed after authorization."""

    def __init__(self) -> None:
        super().__init__("原图片已变更，请刷新后重试")


@dataclass(frozen=True)
class StoredImage:
    image_id: int
    game_id: int
    image_type: str
    entity_key: Optional[str]
    storage_path: str
    storage_type: str
    created_at: Optional[datetime]
    version: Optional[int]
    scope: str

    @classmethod
    def capture(cls, image: Image) -> StoredImage:
        metadata: dict[str, object] = image.metadata_json if isinstance(image.metadata_json, dict) else {}
        return cls(
            cast(int, image.image_id), cast(int, image.game_id), str(image.image_type),
            cast(Optional[str], image.entity_key), str(image.storage_path),
            str(image.storage_type or "local"), cast(Optional[datetime], image.created_at),
            cast(Optional[int], image.version),
            json.dumps([metadata.get(key) for key in ("batch_id", "slot_index", "origin_revision")]),
        )

    def fingerprint(self) -> str:
        data = json.dumps(asdict(self), default=str, sort_keys=True)
        return hashlib.sha256(data.encode()).hexdigest()

    def reload(self, db: Session, *, for_update: bool = False) -> Optional[Image]:
        """A refreshed ORM object may be a different row at the same primary key."""
        current = db.get(Image, self.image_id, populate_existing=True, with_for_update=for_update)
        if current is None or self.capture(current) != self:
            return None
        return current

    def can_remove_file(self, db: Session, storage: ImageStorageService) -> bool:
        """Keep a file if any other row or active image may still use it."""
        return _unreferenced(db, storage, self.storage_path, self.storage_type, self)


def snapshot_image_ids(db: Session, game_id: int, images: Iterable[StoredImage]) -> set[int]:
    """Keep exact identities, including inactive images in an earlier branch."""
    candidates = {
        image.image_id: image.fingerprint() for image in images
        if image.game_id == game_id and image.image_id is not None
        and image.image_type in ("character", "item", "location", "landmark")
    }
    if not candidates:
        return set()
    retained: set[int] = set()
    snapshots = db.query(encoded_collection_images(db)).filter(
        GameState.game_id == game_id, GameState.collection_images.isnot(None)
    )
    for (raw,) in snapshots.yield_per(128):
        refs = decode_collection_images(raw)
        if refs is None:
            # A newer format may reference any of these files.
            return set(candidates)
        retained.update(
            ref.image_id for ref in refs if candidates.get(ref.image_id) == ref.fingerprint
        )
        if len(retained) == len(candidates):
            break
    return retained


class _OwnerPath(NamedTuple):
    image_id: Optional[int]
    scene_id: Optional[int]
    path: str


def _owner_paths(db: Session, names: Optional[set[str]]) -> Iterable[_OwnerPath]:
    # Only OSS object keys retain the filename. Local links can have any name.
    images = select(Image.image_id, literal(None), Image.storage_path)
    scenes = select(literal(None), SceneImage.scene_id, SceneImage.storage_path)
    if names is not None:
        images = images.filter(or_(*(Image.storage_path.endswith(name, autoescape=True) for name in names)))
        scenes = scenes.filter(or_(*(SceneImage.storage_path.endswith(name, autoescape=True) for name in names)))
    for row in db.connection().execute(images.union_all(scenes)):
        yield _OwnerPath(*row)


def _local_identities(storage: ImageStorageService, path: str) -> Iterable[object]:
    """Match the reader's current path and the legacy absolute file, as in reference_matcher."""
    relative = storage._local_url_path(path)
    yield relative
    for candidate in (relative,) if relative == path else (relative, path):
        # A broken legacy root may still have a valid current projection or vice versa.
        # Permission and I/O failures leave ownership unknown, so defer cleanup.
        if "\x00" in candidate:
            continue
        try:
            stat = os.stat(os.path.join(storage.local_path, candidate))
        except OSError as error:
            if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG):
                continue
            raise
        yield (stat.st_dev, stat.st_ino)


def prepare_local_paths(db: Session, storage: ImageStorageService) -> dict[_OwnerPath, tuple[object, ...]]:
    """Resolve existing aliases before acquiring the game lock. Never cache row ownership."""
    paths = list(_owner_paths(db, None))
    db.rollback()
    return {owner: tuple(_local_identities(storage, owner.path)) for owner in paths}


def unshared_locked_images(
    db: Session, storage: ImageStorageService, assets: list[StoredImage],
    local_paths: Optional[dict[_OwnerPath, tuple[object, ...]]] = None,
) -> list[StoredImage]:
    """Only the exact inactive rows held for update can exempt their own paths."""
    keys = {a: key for a in assets if (key := storage.deletion_key(a.storage_path, a.storage_type))}
    if not keys:
        return []
    # Index all targets together. Resolve each reader once, not once per target.
    local: dict[object, set[int]] = {}
    for asset, key in keys.items():
        if asset.storage_type == "local":
            for identity in _local_identities(storage, key):
                local.setdefault(identity, set()).add(asset.image_id)
    oss = {
        a.image_id: storage.reference_matcher(key, "oss")
        for a, key in keys.items() if a.storage_type == "oss"
    }
    names = None if local else {Path(key).name for key in keys.values()}
    shared: set[int] = set()
    known = local_paths or {}
    for owner in _owner_paths(db, names):
        if local:
            # Recheck aliases registered between preflight and the game lock.
            for identity in known.get(owner) or _local_identities(storage, owner.path):
                if identity in local:
                    shared.update(i for i in local[identity] if i != owner.image_id)
        for image_id, matches in oss.items():
            if image_id != owner.image_id and matches(owner.path):
                shared.add(image_id)
    return [asset for asset in keys if asset.image_id not in shared]


def retirement_files(
    db: Session, storage: ImageStorageService, assets: list[StoredImage],
) -> dict[StoredImage, os.stat_result]:
    """Keep the marker if the store cannot fence new owners or verify a local file."""
    if db.get_bind().dialect.name != "sqlite":
        return {}
    files = {}
    for asset in assets:
        if asset.storage_type != "local" or not storage.deletion_key(asset.storage_path, "local"):
            continue
        try:
            info = storage.get_full_path(asset.storage_path).lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            files[asset] = info
    return files


def _sqlite_version(conn: Connection) -> tuple[object, int, int]:
    # data_version compares commits by OTHER handles only, on the same handle.
    # total_changes covers a writer that borrowed ours while checking files.
    handle = conn.connection.driver_connection
    if not isinstance(handle, sqlite3.Connection):
        raise RuntimeError("File cleanup requires a native SQLite connection")
    return handle, handle.total_changes, conn.exec_driver_sql("PRAGMA data_version").scalar_one()


def _file_stamp(info: os.stat_result) -> tuple[int, int, int, int]:
    # Rename changes ctime. A replacement clone still has a new inode.
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _move_if_owned(
    db: Session, source: Path, expected: os.stat_result, version: tuple[object, int, int],
) -> None:
    directory = Path(tempfile.mkdtemp(prefix=".retired-", dir=source.parent))
    moved = directory / "file"
    try:
        conn = db.connection()
        try:
            # Only fence the version check and the same-directory rename.
            # No owner enumeration, remote I/O, or unlink under a write lock.
            timeout = int(conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one())
            conn.exec_driver_sql("PRAGMA busy_timeout = 0")
            try:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
            finally:
                conn.exec_driver_sql(f"PRAGMA busy_timeout = {timeout}")
            if _sqlite_version(conn) != version:
                return
            current = source.lstat()
            if _file_stamp(current) != _file_stamp(expected) or current.st_ctime_ns != expected.st_ctime_ns:
                return
            source.rename(moved)
        finally:
            db.rollback()

        if _file_stamp(moved.lstat()) != _file_stamp(expected):
            # A concurrent writer replaced the source at rename. Restore the
            # replacement without ever overwriting another, even newer file.
            os.link(moved, source, follow_symlinks=False)
        moved.unlink()
    finally:
        directory.rmdir()


def delete_released_files(
    db: Session, storage: ImageStorageService, files: dict[StoredImage, os.stat_result],
) -> None:
    """Remove only a proven local version, after committing the row deletion."""
    for asset, expected in files.items():
        try:
            key = storage.deletion_key(asset.storage_path, "local")
            if not key:
                continue
            # Do not exempt even a reused ID. Resolve aliases off the connection.
            version = _sqlite_version(db.connection())
            paths = list(_owner_paths(db, None))
            db.rollback()
            target = set(_local_identities(storage, key))
            if any(not target.isdisjoint(_local_identities(storage, owner.path)) for owner in paths):
                continue

            # Another handle or a new commit invalidates all prior evidence,
            # even for an unchanged path that could now be a new alias.
            current = _sqlite_version(db.connection())
            if current != version:
                if any(not target.isdisjoint(_local_identities(storage, owner.path)) for owner in _owner_paths(db, None)):
                    continue
            _move_if_owned(db, storage.get_full_path(key), expected, current)
        except Exception as exc:
            logger.warning("Could not clean up image file: %s", type(exc).__name__)
        finally:
            db.rollback()


def delete_unreferenced_file(
    db: Session,
    storage: ImageStorageService,
    path: str,
    storage_type: str,
    *,
    retired: Optional[StoredImage] = None,
) -> None:
    """Best-effort cleanup of an old image or an unpublished render."""
    try:
        if _unreferenced(db, storage, path, storage_type, retired):
            storage.delete_image(path, storage_type)
    except Exception as exc:
        logger.warning("Could not clean up image file: %s", type(exc).__name__)


def _unreferenced(
    db: Session,
    storage: ImageStorageService,
    path: str,
    storage_type: str,
    retired: Optional[StoredImage],
) -> bool:
    key = storage.deletion_key(path, storage_type)
    if not key:
        return False
    if retired and snapshot_image_ids(db, retired.game_id, [retired]):
        return False
    # A file may be shared by a different game, a migrated path or another
    # kind of record. Never exempt a row just because the path matches.
    matches = storage.reference_matcher(key, storage_type)
    references = db.query(Image.image_id, Image.storage_path)
    scenes = db.query(SceneImage.storage_path)
    if storage_type == "oss":
        # An object key always retains its filename. A local symbolic link
        # can have any name. Stream only IDs and paths for the local check.
        filename = Path(key).name
        references = references.filter(Image.storage_path.endswith(filename, autoescape=True))
        scenes = scenes.filter(SceneImage.storage_path.endswith(filename, autoescape=True))
    for image_id, reference in references.yield_per(256):
        if retired is not None and image_id == retired.image_id:
            current = retired.reload(db)
            if current is not None and not current.is_active:
                continue
        if matches(str(reference)):
            return False
    if retired is not None and retired.image_id is not None:
        if db.query(PortraitCandidateSlot).filter_by(image_id=retired.image_id).first():
            return False
        if db.query(PortraitSelection).filter_by(image_id=retired.image_id).first():
            return False
    return not any(
        matches(str(reference))
        for (reference,) in scenes.yield_per(256)
    )


@dataclass(frozen=True)
class ImageWriteOrigin:
    """Snapshot of the image and game authorized by the request."""

    image: StoredImage
    owner_id: Optional[int]
    game_created_at: Optional[datetime]

    @classmethod
    def capture(cls, image: Image, game: Game) -> ImageWriteOrigin:
        return cls(StoredImage.capture(image), cast(Optional[int], game.user_id),
                   cast(Optional[datetime], game.created_at))

    def matches_game(self, db: Session) -> bool:
        current = db.query(Game.user_id, Game.created_at).filter_by(game_id=self.image.game_id).first()
        return current is not None and tuple(current) == (self.owner_id, self.game_created_at)

    def reload(self, db: Session, *, for_update: bool = False) -> Optional[Image]:
        if not self.matches_game(db):
            return None
        return self.image.reload(db, for_update=for_update)

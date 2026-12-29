"""Read only a saved game's authorized image bytes for model inputs."""

from __future__ import annotations

import errno
import os
import stat
from contextlib import ExitStack
from pathlib import Path
from typing import Union, cast

from sqlalchemy.orm import Session

from src.database.models import Game, Image, SceneImage
from src.services.image_storage import ImageStorageError, ImageStorageService


class PublishedImageReadError(ImageStorageError):
    """A published file exists but local storage failed to serve it."""


def _unavailable() -> ImageStorageError:
    return ImageStorageError("参考图片不可用")


def _parts(key: str) -> list[str]:
    parts = key.split("/")
    if (
        len(parts) != 3 or any(p in ("", ".", "..") for p in parts)
        or "\\" in key or "\x00" in key or not parts[0].isascii()
        or not parts[0].isdecimal() or len(parts[0]) > 19
    ):
        raise _unavailable()
    directory = int(parts[0])
    if str(directory) != parts[0] or not 0 < directory < 2**63:
        raise _unavailable()
    return parts


def read_published_bytes(root: Path, key: str) -> bytes:
    """Read one local image, keeping legacy aliases within the same save and category."""
    parts = _parts(key)
    try:
        base = root.resolve(strict=True)
        target = base.joinpath(*parts).resolve(strict=True)
        if target.parent != base.joinpath(*parts[:2]):
            raise _unavailable()
        return _local_bytes(base, [*parts[:2], target.name])
    except OSError as exc:
        if exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG}:
            raise _unavailable() from exc
        raise PublishedImageReadError("无法读取图片") from exc
    except (RuntimeError, ValueError) as exc:
        raise _unavailable() from exc


def _local_bytes(root: Path, parts: list[str]) -> bytes:
    # Open each entry relative to an already opened directory. A check followed
    # by opening the original path could follow a replaced directory or link.
    with ExitStack() as stack:
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, directory)
        for name in parts[:-1]:
            directory = os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory,
            )
            stack.callback(os.close, directory)
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            raise PublishedImageReadError("无法读取图片")
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size:
            raise _unavailable()
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read()


def read_reference(
    db: Session, storage: ImageStorageService, row: Union[Image, SceneImage], *,
    release_connection: bool = False,
) -> bytes:
    """Resolve the file owner before reading, including the legacy local URL mapping."""
    path = str(row.storage_path)
    kind = str(row.storage_type or storage.storage_type)
    game = cast(int, row.game_id)
    if kind == "local":
        key = storage._local_url_path(path)
    elif kind == "oss":
        key = storage.deletion_key(path, kind) or ""
    else:
        raise _unavailable()
    parts = _parts(key)
    directory = int(parts[0])
    if directory != game and (isinstance(row, SceneImage) or parts[1] == "round_scene"):
        raise _unavailable()
    if directory != game:
        # Copies may share gallery art between saves of one account. A stale
        # directory number, two anonymous saves or a different owner prove nothing.
        rows = db.query(Game.game_id, Game.user_id).filter(Game.game_id.in_((game, directory)))
        owners = {number: owner for number, owner in rows}
        if owners.get(game) is None or owners.get(game) != owners.get(directory):
            raise _unavailable()
    if release_connection:
        db.close()
    try:
        data = read_published_bytes(storage.local_path, key) if kind == "local" else storage.get_image_data(key, kind)
    except (OSError, ValueError, ImageStorageError) as exc:
        raise _unavailable() from exc
    if not data:
        raise _unavailable()
    return data

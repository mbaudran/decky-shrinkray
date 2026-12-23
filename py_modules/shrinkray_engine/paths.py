"""The game's folder and the paths of the files in it."""

import os
import re
import secrets
import stat
from contextlib import suppress
from pathlib import Path

from .model import Game, InstallFolderMissing, LibraryMissing, UnsafePath

PART_NAME = re.compile(r"\.[0-9a-f]{16}\.shrinkray-part")


def is_plain_name(name) -> bool:
    return (
        isinstance(name, str)
        and name not in ("", ".", "..")
        and "/" not in name
        and "\0" not in name
    )


def check_relative(path) -> None:
    if not isinstance(path, str) or not all(map(is_plain_name, path.split("/"))):
        raise UnsafePath(f"{path!r} is not a plain relative path")


def fsync_folder(folder: Path) -> None:
    """Make names created, renamed or deleted in a folder survive power loss."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def install_folder(game: Game, may_be_missing: bool = False) -> Path:
    """The game's folder, if it is a real one directly in steamapps/common.

    With may_be_missing, a folder that is not there is no error, so that a
    restore can make it again.
    """
    steamapps = Path(game.library) / "steamapps"
    if not steamapps.is_dir():
        raise LibraryMissing(f"the Steam library {game.library} is not available")
    given = Path(game.install_dir)
    common = steamapps / "common"
    folder = common / given.name
    if not is_plain_name(given.name) or not _is_same_folder(given.parent, common):
        raise UnsafePath(f"{given} is not directly inside {common}")
    try:
        info = os.lstat(folder)
    except FileNotFoundError:
        if may_be_missing:
            return folder
        raise InstallFolderMissing(f"the game's folder {folder} is gone") from None
    if not stat.S_ISDIR(info.st_mode):
        raise UnsafePath(f"{folder} is not a real folder")
    return folder


def _is_same_folder(one: Path, other: Path) -> bool:
    try:
        return one == other or os.path.samefile(one, other)
    except FileNotFoundError:
        return False


def resolve_inside(folder: Path, relative: str) -> Path:
    """The path of a game file, which may not exist.

    Raises UnsafePath if it could lead out of the folder: an absolute path,
    a "..", or a symlink among its parent folders. The file itself is not
    looked at.
    """
    check_relative(relative)
    parent = Path(folder)
    for name in relative.split("/")[:-1]:
        parent = parent / name
        try:
            info = os.lstat(parent)
        except FileNotFoundError:
            break
        if not stat.S_ISDIR(info.st_mode):
            raise UnsafePath(
                f"{relative!r} passes through something not a folder", relative
            )
    return Path(folder) / relative


def is_original(info: os.stat_result, file: dict) -> bool:
    """Whether a file's lstat is that of the file the manifest describes."""
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_size == file["size"]
        and info.st_mtime_ns == file["mtime_ns"]
    )


def identity(info: os.stat_result) -> tuple:
    """What changes when a file is replaced, written to or touched."""
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def discard(path: Path) -> None:
    """Remove an unfinished file, if that is possible."""
    with suppress(OSError):
        os.unlink(path)


def part_path(target: Path) -> Path:
    """A new temporary name beside a game file that is being restored."""
    return target.with_name(f".{secrets.token_hex(8)}.shrinkray-part")


def game_parents(folder: Path, manifest: dict) -> list:
    """The existing folders that hold the manifest's files.

    One that is no longer safely inside the game's folder is left out. The
    jobs find out about it, and stop, when they look at the files in it.
    """
    parents = {}
    for file in manifest["files"]:
        with suppress(UnsafePath):
            parents[resolve_inside(folder, file["path"]).parent] = None
    return [parent for parent in parents if parent.is_dir()]


def flush_folders(folder: Path, manifest: dict) -> set:
    """Flush every existing folder from steamapps/common to the files' own.

    Returns these folders. Raises UnsafePath if one was replaced.
    """
    folders = {folder.parent, folder}
    for file in manifest["files"]:
        parent = resolve_inside(folder, file["path"]).parent
        while parent not in folders:
            folders.add(parent)
            parent = parent.parent
    existing = {path for path in folders if path.is_dir()}
    for path in existing:
        fsync_folder(path)
    return existing


def clean_all_parts(folder: Path) -> None:
    """clean_parts without a manifest: look in every real folder of the game."""
    for parent, _, names in os.walk(folder):
        for name in filter(PART_NAME.fullmatch, names):
            os.unlink(os.path.join(parent, name))


def clean_parts(folder: Path, manifest: dict) -> None:
    """Remove what a killed restore left half-written among the game's files."""
    for parent in game_parents(folder, manifest):
        for name in os.listdir(parent):
            if PART_NAME.fullmatch(name):
                os.unlink(parent / name)

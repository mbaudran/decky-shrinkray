"""The game's folder and the paths of the files in it."""

import os
import re
import secrets
import stat
from pathlib import Path

from .model import Game, UnsafePath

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


def install_folder(game: Game) -> Path:
    """The game's folder, if it is a real one directly in steamapps/common."""
    common = Path(game.library) / "steamapps" / "common"
    given = Path(game.install_dir)
    folder = common / given.name
    try:
        if (
            is_plain_name(given.name)
            and os.path.samefile(given.parent, common)
            and stat.S_ISDIR(os.lstat(folder).st_mode)
        ):
            return folder
    except FileNotFoundError:
        pass
    raise UnsafePath(f"{given} is not a folder directly inside {common}")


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
            raise UnsafePath(f"{relative!r} passes through something not a folder")
    return Path(folder) / relative


def is_original(info: os.stat_result, file: dict) -> bool:
    """Whether a file's lstat is that of the file the manifest describes."""
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_size == file["size"]
        and info.st_mtime_ns == file["mtime_ns"]
    )


def part_path(target: Path) -> Path:
    """A new temporary name beside a game file that is being restored."""
    return target.with_name(f".{secrets.token_hex(8)}.shrinkray-part")


def game_parents(folder: Path, manifest: dict) -> list:
    """The existing folders that hold the manifest's files."""
    parents = {
        resolve_inside(folder, file["path"]).parent: None
        for file in manifest["files"]
    }
    return [parent for parent in parents if parent.is_dir()]


def clean_parts(folder: Path, manifest: dict) -> None:
    """Remove what a killed restore left half-written among the game's files."""
    for parent in game_parents(folder, manifest):
        for name in os.listdir(parent):
            if PART_NAME.fullmatch(name):
                os.unlink(parent / name)

"""The data the engine's parts pass to each other, and the engine's errors."""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Game:
    appid: int
    name: str
    library: Path  # the folder that holds steamapps
    install_dir: Path  # full path, directly inside steamapps/common
    last_updated: int  # seconds since 1970, from Steam's manifest
    size: int


@dataclass(frozen=True)
class FileEntry:
    """A file as it was when scanned.

    A path is relative to the install folder. Bytes that are not UTF-8 are
    kept the way os.fsdecode gives them.
    """

    path: str
    size: int
    mode: int
    mtime_ns: int


class EngineError(Exception):
    """Base of every error the engine raises on purpose."""


class BadInput(EngineError, ValueError):
    """The caller asked for something that makes no sense."""


class LibraryMissing(EngineError):
    """The Steam library is not there, such as a microSD card taken out."""


class InstallFolderMissing(EngineError):
    """The library is there, but the game's folder is not."""


class ToolMissing(EngineError):
    """A compression tool is neither installed nor bundled."""


class ToolFailed(EngineError):
    """A compression tool stopped with an error."""


class SourceChanged(EngineError):
    """A game file is no longer the one that was scanned. It was kept."""


class NoSpace(EngineError):
    """The drive is too full to go on. Nothing was lost."""


class AlreadyPacked(EngineError):
    """The game already has a store, finished or not."""


class Conflict(EngineError):
    """Other files are where the originals belong. Both copies were kept."""

    def __init__(self, paths: list):
        super().__init__(f"other files are in the way: {', '.join(paths)}")
        self.paths = paths


class Damaged(EngineError):
    """A chunk is missing, or does not give back the original data."""

    def __init__(self, chunk: str):
        super().__init__(f"compressed file {chunk} is missing or damaged")
        self.chunk = chunk


class Busy(EngineError):
    """Another worker is already busy with this game."""


class BadStore(EngineError):
    """The manifest or journal is missing, damaged, or belongs to another game."""


class UnsafePath(EngineError):
    """A path is not plainly inside the game's own folder."""

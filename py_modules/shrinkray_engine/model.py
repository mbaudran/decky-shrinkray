"""The data the engine's parts pass to each other, and the engine's errors."""

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional, Sequence


@dataclass(frozen=True)
class Game:
    appid: int
    name: str
    library: Path  # the folder that holds steamapps
    install_dir: Path  # full path, directly inside steamapps/common
    last_updated: int  # seconds since 1970, from Steam's manifest
    size: int
    state_flags: int = 0  # Steam's StateFlags; 4 is installed, with nothing to do
    depots: tuple = ()  # (depot id, manifest id) of each installed part


@dataclass(frozen=True)
class FileEntry:
    """A file as it was when scanned.

    A path is relative to the install folder. Bytes that are not UTF-8 are
    kept the way os.fsdecode gives them.

    sha1s holds what the content may be, according to Steam. inode and ctime_ns
    are only known once the content was checked. They show whether the file was
    touched since then, even if its size and mtime were set back.
    """

    path: str
    size: int
    mode: int
    mtime_ns: int
    sha1s: tuple = ()
    inode: Optional[int] = None
    ctime_ns: Optional[int] = None


class EngineError(Exception):
    """Base of every error the engine raises on purpose."""


class BadInput(EngineError, ValueError):
    """The caller asked for something that makes no sense."""


class LibraryMissing(EngineError):
    """The Steam library is not there, such as a microSD card taken out."""


class InstallFolderMissing(EngineError):
    """The library is there, but the game's folder is not."""


class UnsupportedDrive(EngineError):
    """The game is on a drive whose file system is not safe to work with."""


class AppManifestUnreadable(EngineError):
    """Steam's notes about a game are damaged, or are being written right now."""


class DepotListUnreadable(EngineError):
    """Steam's list of a depot's files is missing, damaged or encrypted."""


class ToolMissing(EngineError):
    """A compression tool is neither installed nor bundled."""


class ToolFailed(EngineError):
    """A compression tool stopped with an error.

    status is its exit status, below 0 if a signal killed it, or None.
    """

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status

    @property
    def killed(self) -> bool:
        """Whether something ended the tool, such as the system out of memory."""
        return self.status is not None and self.status < 0


class ChangeReason(Enum):
    UPDATED = "updated"  # its size, time or kind is another
    MISSING = "missing"
    CAME_BACK = "came back"  # it was compressed and deleted, and is there again
    CONTENT = "content differs"  # though size and time are the same


class SourceChanged(EngineError):
    """A game file is no longer the one that was scanned. It was kept."""

    MESSAGES = {
        ChangeReason.UPDATED: "changed since it was scanned",
        ChangeReason.MISSING: "is gone",
        ChangeReason.CAME_BACK: "came back during the job",
        ChangeReason.CONTENT: "is not the file that was compressed",
    }

    def __init__(self, path: str, reason: ChangeReason):
        super().__init__(f"{path} {self.MESSAGES[reason]}")
        self.path = path
        self.reason = reason


class NoSpace(EngineError):
    """The drive is too full to go on. Nothing was lost.

    needed and free are bytes, or None if the drive filled up during the job.
    """

    def __init__(self, needed: Optional[int] = None, free: Optional[int] = None):
        message = "not enough free space on the drive"
        if needed is not None:
            message += f": {needed} bytes must be free, but only {free} are"
        super().__init__(message)
        self.needed = needed
        self.free = free


class DriveError(EngineError):
    """The drive refused something: read-only, a fault, or no permission.

    The original OSError is its __cause__.
    """


class AlreadyPacked(EngineError):
    """The game already has a store, finished or not."""


class Conflict(EngineError):
    """Other files are where the originals belong. Both copies were kept."""

    def __init__(self, paths: list):
        super().__init__(f"other files are in the way: {', '.join(paths)}")
        self.paths = paths


class UndoImpossible(EngineError):
    """A restore kept files that a compression would refuse. It can be finished."""

    def __init__(self, paths: list):
        super().__init__(
            "this restore can't be undone, but it can be finished: it kept files "
            "whose content or date is not the one that was compressed: "
            f"{', '.join(paths)}"
        )
        self.paths = paths


class Damaged(EngineError):
    """A chunk is missing, or does not give back the original data.

    After a restore, chunks lists every damaged chunk it met, chunk is the
    first of them, and files lists what could not be given back.

    __cause__ is the error behind it, or None if the data was simply wrong. If it
    is a ToolFailed that says killed, the chunk may be fine: try again.
    """

    def __init__(self, chunk: str, chunks: Sequence = (), files: Sequence = ()):
        self.chunk = chunk
        self.chunks = list(chunks) or [chunk]
        self.files = list(files)
        message = f"missing or damaged compressed files: {', '.join(self.chunks)}"
        if self.files:
            message += f"; not restored: {', '.join(self.files)}"
        super().__init__(message)


class Busy(EngineError):
    """Another worker is already busy with this game."""


class BadStore(EngineError):
    """The manifest or journal is missing, damaged, or belongs to another game."""


class NewerStore(BadStore):
    """A newer ShrinkRay made it. It is fine, but this one can't read it."""


class OtherFolder(BadStore):
    """The game's install folder has another name than when it was compressed.

    before and now are the two names, and appid is the game's. The archive is
    fine: in a folder of the old name, it can be restored. The restore kit does
    that.
    """

    def __init__(self, appid: int, before: str, now: str):
        super().__init__(f"the game was compressed in {before!r}, and is in {now!r}")
        self.appid = appid
        self.before = before
        self.now = now


class UnsafePath(EngineError):
    """A path is not plainly inside the game's own folder.

    path is the one of the game file it is about, if there is one.
    """

    def __init__(self, message: str, path: Optional[str] = None):
        super().__init__(message)
        self.path = path

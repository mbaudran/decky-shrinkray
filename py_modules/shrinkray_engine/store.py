"""A game's store: its compressed chunks, manifest and journal on disk.

Compressing, restoring and recovery all work through this.

    <library>/steamapps/.shrinkray/<appid>/
        manifest.json    what was compressed; complete before the first chunk
        journal.jsonl    what happened since, one flushed JSON line per event
        00000.zst ...    chunks
        restore-kit/     what restores the game without the plugin; no game data
        <token>.tmp      what is unfinished, such as a chunk or a restore kit;
                         removed when the next job starts
    <library>/steamapps/.shrinkray/<appid>.lock
    <library>/steamapps/.shrinkray/<appid>.trash-<token>/

The lock file is beside the store and is never removed. If it were inside,
removing the store would let one worker hold the lock of a deleted file
while a second one locks its replacement.

The restore kit is written after "started" and before the first deletion, and
again whenever a compression is continued. kit.py tells what is in it.
"""

import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterator, Optional, Union

from .manifest import CHUNK_NAME, check_manifest, is_count
from .methods import Method, decompress
from .model import (
    BadStore,
    Busy,
    Damaged,
    DriveError,
    EngineError,
    Game,
    LibraryMissing,
    NoSpace,
    OtherFolder,
    ToolFailed,
)
from .paths import clean_parts, fsync_folder, install_folder, resolve_inside

MANIFEST = "manifest.json"
JOURNAL = "journal.jsonl"
RESTORE_KIT = "restore-kit"
TEMPORARY_NAME = re.compile(r"[0-9a-f]{16}\.tmp")
STORE_NAME = re.compile(r"[1-9][0-9]*")
TRASH_NAME = re.compile(r"([0-9]+)\.trash-[0-9a-f]{16}")


@contextmanager
def full_disk_as_no_space():
    """Raise NoSpace for a full drive or a used-up quota."""
    try:
        yield
    except OSError as error:
        if error.errno in (errno.ENOSPC, errno.EDQUOT):
            raise NoSpace() from error
        raise


@contextmanager
def only_engine_errors():
    """Raise NoSpace or DriveError for what the drive refuses.

    For the functions that callers of the engine use. Store.lock has already
    turned the error into LibraryMissing if that is what it was. Mistakes in
    the code, such as a TypeError, are not touched.
    """
    try:
        with full_disk_as_no_space():
            yield
    except OSError as error:
        raise DriveError(f"the drive refused something: {error}") from error


@dataclass(frozen=True)
class OpenJob:
    manifest: dict
    folder: Path  # the game's install folder
    verified: dict  # as Store.verified() gives it; the job keeps it up to date


def store_dir(game: Game) -> Path:
    return Path(game.library) / "steamapps" / ".shrinkray" / str(game.appid)


class Store:
    """One game's store. Anything that writes needs the lock to be held."""

    def __init__(self, game_dir: Union[Path, str]):
        self.path = Path(game_dir)

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Hold this game for one worker, or raise Busy at once.

        The system lets go of the lock when the holder dies.

        An error of the job becomes LibraryMissing if the library is gone:
        without its card, everything looks missing or damaged.
        """
        try:
            with suppress(FileExistsError):
                os.mkdir(self.path.parent)
            path = self.path.with_name(self.path.name + ".lock")
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        except FileNotFoundError as error:
            raise LibraryMissing("the Steam library is not available") from error
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise Busy("another job is working on this game") from error
            with self.library_missing_first():
                yield
        finally:
            os.close(fd)

    @contextmanager
    def library_missing_first(self) -> Iterator[None]:
        """Raise LibraryMissing for any error if the library is gone."""
        try:
            yield
        except (EngineError, OSError) as error:
            if not self.has_library():
                raise LibraryMissing("the Steam library is gone") from error
            raise

    def has_library(self) -> bool:
        return os.path.isdir(self.path.parent.parent)

    def open_job(self, game: Game, folder_may_be_missing: bool = False) -> OpenJob:
        """Start or continue a job: tidy up, check, and read the state.

        A killed worker may have written a line or a name without flushing it.
        All of it is flushed here, so what the job reads and then relies on to
        delete files cannot be undone by a power cut.

        With folder_may_be_missing, the job's folder may not exist. The caller
        then has to make it.
        """
        folder = install_folder(game, folder_may_be_missing)
        self.clean()
        manifest = self.read_manifest_of(game)
        clean_parts(folder, manifest)
        with suppress(FileNotFoundError):
            with open(self.path / JOURNAL, "rb+") as journal:
                os.fsync(journal.fileno())
        self._fsync_folders()
        return OpenJob(manifest, folder, self.verified())

    # Manifest

    @full_disk_as_no_space()
    def write_manifest(self, manifest: dict) -> None:
        """Write the manifest in one step, creating the store if needed."""
        check_manifest(manifest)
        for folder in (self.path.parent, self.path):
            with suppress(FileExistsError):
                os.mkdir(folder)
        temporary = self.temporary()
        try:
            with open(temporary, "xb") as out:
                out.write(json.dumps(manifest).encode("ascii"))
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, self.path / MANIFEST)
        except OSError:
            with suppress(OSError):
                os.unlink(temporary)
            raise
        self._fsync_folders()

    def read_manifest(self) -> dict:
        try:
            manifest = json.loads((self.path / MANIFEST).read_bytes())
        except FileNotFoundError as error:
            raise BadStore("this game has no manifest") from error
        except ValueError as error:
            raise BadStore(f"the manifest is damaged: {error}") from error
        check_manifest(manifest)
        return manifest

    def read_manifest_of(self, game: Game) -> dict:
        """The manifest, if it is about this game in the folder it has now."""
        manifest = self.read_manifest()
        if manifest["appid"] != game.appid:
            raise BadStore("the store belongs to another game")
        now = Path(game.install_dir).name
        if manifest["install_dir"] != now:
            raise OtherFolder(game.appid, manifest["install_dir"], now)
        return manifest

    def _fsync_folders(self) -> None:
        for folder in (self.path, self.path.parent, self.path.parent.parent):
            fsync_folder(folder)

    # Journal

    @full_disk_as_no_space()
    def append(self, event: dict) -> None:
        """Add an event. It is on disk when this returns, and gone if it raises."""
        line = json.dumps(event).encode("ascii") + b"\n"
        path = self.path / JOURNAL
        is_new = not path.exists()
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        with open(fd, "rb+", buffering=0) as journal:
            end = _end_of_last_line(journal)
            try:
                os.ftruncate(fd, end)  # a torn line must not touch this one
                journal.seek(end)
                rest = memoryview(line)
                while rest:
                    rest = rest[journal.write(rest) :]
                os.fsync(fd)
            except OSError:
                with suppress(OSError):
                    os.ftruncate(fd, end)
                    os.fsync(fd)
                raise
        if is_new:
            fsync_folder(self.path)

    def events(self) -> list:
        """All events so far.

        An unfinished last line is ignored: nothing was done on the strength
        of it, because append had not returned. Any other bad line is an error.
        """
        try:
            data = (self.path / JOURNAL).read_bytes()
        except FileNotFoundError:
            return []
        events = []
        for number, line in enumerate(data.split(b"\n")[:-1], start=1):
            try:
                event = json.loads(line)
            except ValueError:
                event = None
            if not isinstance(event, dict) or not isinstance(event.get("event"), str):
                raise BadStore(f"the journal is damaged at line {number}")
            events.append(event)
        return events

    def verified(self) -> dict:
        """Map each chunk whose latest event is "verified" to that event."""
        verified = {}
        for event in self.events():
            if event["event"] not in ("verified", "dropped"):
                continue
            chunk = event.get("chunk")
            sound = isinstance(chunk, str) and CHUNK_NAME.fullmatch(chunk)
            if event["event"] == "verified":
                sound = (
                    sound
                    and isinstance(event.get("piece_hashes"), list)
                    and is_count(event.get("compressed_size"))
                )
            if not sound:
                raise BadStore(f"the journal has a damaged {event['event']} event")
            if event["event"] == "verified":
                verified[chunk] = event
            else:
                verified.pop(chunk, None)
        return verified

    # Chunks

    def chunk_path(self, chunk: str) -> Path:
        return self.path / chunk

    def is_good(self, chunk: str, verified: dict) -> bool:
        """Whether a chunk can stand in for the originals it holds."""
        event = verified.get(chunk)
        if event is None:
            return False
        try:
            info = os.lstat(self.chunk_path(chunk))
        except FileNotFoundError:
            return False
        return stat.S_ISREG(info.st_mode) and info.st_size == event["compressed_size"]

    def read_chunk(
        self,
        chunk: str,
        lengths: list,
        hashes: list,
        method: Method,
        bin_dir: Optional[Path],
    ) -> Iterator[tuple]:
        """Decompress a chunk, yielding (piece number, block).

        Raises Damaged unless the pieces have exactly these lengths and
        SHA-256 hashes. That can come after some blocks, so a piece may not
        be relied on until the next piece begins or the iteration finishes:
        its hash has been checked by then.
        """
        if len(lengths) != len(hashes):
            raise Damaged(chunk)
        number = 0
        taken = 0
        digest = hashlib.sha256()
        try:
            with closing(decompress(method, self.chunk_path(chunk), bin_dir)) as blocks:
                for block in blocks:
                    rest = memoryview(block)
                    while rest:
                        if number == len(lengths):
                            raise Damaged(chunk)
                        part = rest[: lengths[number] - taken]
                        rest = rest[len(part) :]
                        taken += len(part)
                        digest.update(part)
                        yield number, part
                        if taken == lengths[number]:
                            if digest.hexdigest() != hashes[number]:
                                raise Damaged(chunk)
                            number += 1
                            taken = 0
                            digest = hashlib.sha256()
        except (ToolFailed, FileNotFoundError) as error:
            raise Damaged(chunk) from error
        if number != len(lengths):
            raise Damaged(chunk)

    # Leftovers and removal

    def temporary(self) -> Path:
        """A new name for an unfinished file in the store."""
        return self.path / f"{secrets.token_hex(8)}.tmp"

    def clean(self) -> None:
        """Remove what is unfinished and half-removed stores of this game."""
        with suppress(FileNotFoundError):
            for name in os.listdir(self.path):
                if TEMPORARY_NAME.fullmatch(name):
                    path = self.path / name
                    if stat.S_ISDIR(os.lstat(path).st_mode):
                        shutil.rmtree(path)
                    else:
                        os.unlink(path)
        delete_trash(self.path.parent, self.path.name)

    def remove(self) -> None:
        """Remove the whole store. It stops being one in a single step."""
        trash = self._trash()
        os.rename(self.path, trash)
        fsync_folder(self.path.parent)
        shutil.rmtree(trash, ignore_errors=True)

    def _trash(self) -> Path:
        """A new name for a folder that only waits to be deleted."""
        return self.path.with_name(f"{self.path.name}.trash-{secrets.token_hex(8)}")

    @contextmanager
    def nameless_file(self) -> Iterator[BinaryIO]:
        """A file on the game's drive that is gone when it is closed.

        It loses its name before it is used, so it also goes when the process
        is killed. If that happens before, it is in the trash already. The store
        itself need not exist, and is not made.
        """
        trash = self._trash()
        os.mkdir(trash)
        try:
            file = open(trash / "test", "xb", buffering=0)
        finally:
            shutil.rmtree(trash, ignore_errors=True)
        with file:
            yield file


@only_engine_errors()
def stored_appids(library: Path) -> list[int]:
    """The app ids that have a store in a library, whatever state it is in."""
    steamapps = Path(library) / "steamapps"
    try:
        names = os.listdir(steamapps / ".shrinkray")
    except FileNotFoundError:
        names = []
    if not steamapps.is_dir():
        raise LibraryMissing(f"the Steam library {library} is not available")
    return sorted(int(name) for name in names if STORE_NAME.fullmatch(name))


def delete_trash(stores: Path, appid: Optional[str] = None) -> None:
    """Delete what is left of removed stores, of one game or of all.

    This needs no lock. A store is only given such a name to be deleted, and no
    live store ever has one.
    """
    try:
        names = os.listdir(stores)
    except FileNotFoundError:
        return
    matches = filter(None, map(TRASH_NAME.fullmatch, names))
    found = [match[0] for match in matches if appid in (None, match[1])]
    if found:
        # Or a power cut could bring back the old name, half emptied.
        fsync_folder(stores)
    for name in found:
        shutil.rmtree(stores / name, ignore_errors=True)


def check_missing_files(
    store: Store, manifest: dict, folder: Path, verified: dict
) -> None:
    """Raise Damaged if a file is neither in the game's folder nor in good chunks.

    A pack must call this before it deletes anything. A restore does not: it
    gives back what it can, and keeps the chunks of the rest.
    """
    for file in manifest["files"]:
        try:
            os.lstat(resolve_inside(folder, file["path"]))
        except FileNotFoundError:
            for piece in file["pieces"]:
                if not store.is_good(piece["chunk"], verified):
                    raise Damaged(piece["chunk"]) from None


def _end_of_last_line(journal: BinaryIO) -> int:
    size = journal.seek(0, os.SEEK_END)
    if size == 0:
        return 0
    journal.seek(size - 1)
    if journal.read(1) == b"\n":
        return size
    journal.seek(0)
    return journal.read().rfind(b"\n") + 1

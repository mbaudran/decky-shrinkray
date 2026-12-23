"""A game's store: its compressed chunks, manifest and journal on disk.

Everything compressing, restoring and recovery share is here.

    <library>/steamapps/.shrinkray/<appid>/
        manifest.json    what was compressed; complete before the first chunk
        journal.jsonl    what happened since, one flushed JSON line per event
        00000.zst ...    chunks
        <token>.tmp      unfinished files, removed when the next job starts
    <library>/steamapps/.shrinkray/<appid>.lock
    <library>/steamapps/.shrinkray/<appid>.trash-<token>/

The lock file is beside the store and is never removed. If it were inside,
removing the store would let one worker hold the lock of a deleted file
while a second one locks its replacement.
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
from typing import BinaryIO, Iterator, NamedTuple, Optional, Union

from .methods import METHODS, Method, decompress
from .model import (
    BadStore,
    Busy,
    Damaged,
    Game,
    NoSpace,
    ToolFailed,
    UnsafePath,
)

VERSION = 1
MANIFEST = "manifest.json"
JOURNAL = "journal.jsonl"
CHUNK_NAME = re.compile(r"[0-9]+\.(lz4|zst|xz)")
TEMPORARY_NAME = re.compile(r"[0-9a-f]{16}\.tmp")
PART_NAME = re.compile(r"\.[0-9a-f]{16}\.shrinkray-part")


@contextmanager
def full_disk_as_no_space():
    """Raise NoSpace for a full drive or a used-up quota."""
    try:
        yield
    except OSError as error:
        if error.errno in (errno.ENOSPC, errno.EDQUOT):
            raise NoSpace("not enough free space on the drive") from error
        raise


def fsync_folder(folder: Path) -> None:
    """Make names created, renamed or deleted in a folder survive power loss."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# Game files


def install_folder(game: Game) -> Path:
    """The game's folder, if it is a real one directly in steamapps/common."""
    common = Path(game.library) / "steamapps" / "common"
    given = Path(game.install_dir)
    folder = common / given.name
    try:
        if (
            _is_plain_name(given.name)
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
    _check_relative(relative)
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


# Manifest contents


class Piece(NamedTuple):
    file: dict  # the file's record in the manifest
    file_offset: int  # where the piece starts in that file
    length: int


def chunk_pieces(manifest: dict) -> dict:
    """Map each chunk to its pieces, in the order they are stored in it."""
    chunks = {}
    for file in manifest["files"]:
        file_offset = 0
        for piece in file["pieces"]:
            pieces = chunks.setdefault(piece["chunk"], [])
            pieces.append((piece["offset"], Piece(file, file_offset, piece["length"])))
            file_offset += piece["length"]
    return {
        chunk: [piece for _, piece in sorted(pieces, key=lambda item: item[0])]
        for chunk, pieces in chunks.items()
    }


def check_manifest(manifest: dict) -> None:
    """Raise unless every field is sound and every byte of every file has a place."""
    try:
        if manifest["version"] != VERSION:
            raise BadStore(f"unknown manifest version {manifest['version']!r}")
        if not _is_plain_name(manifest["install_dir"]):
            raise UnsafePath(f"bad install folder {manifest['install_dir']!r}")
        sound = (
            type(manifest["appid"]) is int
            and isinstance(manifest["name"], str)
            and manifest["method"] in METHODS
            and len(manifest["files"]) > 0
        )
        paths = set()
        used = {}
        for file in manifest["files"]:
            _check_relative(file["path"])
            paths.add(file["path"])
            sound = (
                sound
                and _is_count(file["mode"])
                and type(file["mtime_ns"]) is int
                and _is_count(file["size"])
                and file["size"] == sum(p["length"] for p in file["pieces"]) > 0
            )
            for piece in file["pieces"]:
                sound = (
                    sound
                    and CHUNK_NAME.fullmatch(piece["chunk"]) is not None
                    and _is_count(piece["offset"])
                    and _is_count(piece["length"])
                    and piece["length"] > 0
                )
                used.setdefault(piece["chunk"], []).append(
                    (piece["offset"], piece["length"])
                )
        sound = sound and len(paths) == len(manifest["files"])
        for places in used.values():
            end = 0
            for offset, length in sorted(places):
                sound = sound and offset == end
                end = offset + length
    except (KeyError, TypeError, AttributeError) as error:
        raise BadStore(f"the manifest is damaged: {error!r}") from error
    if not sound:
        raise BadStore("the manifest is damaged")


def _is_count(value) -> bool:
    return type(value) is int and value >= 0


def _is_plain_name(name) -> bool:
    return (
        isinstance(name, str)
        and name not in ("", ".", "..")
        and "/" not in name
        and "\0" not in name
    )


def _check_relative(path) -> None:
    if not isinstance(path, str) or not all(map(_is_plain_name, path.split("/"))):
        raise UnsafePath(f"{path!r} is not a plain relative path")


# The store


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
        """
        try:
            with suppress(FileExistsError):
                os.mkdir(self.path.parent)
            path = self.path.with_name(self.path.name + ".lock")
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        except FileNotFoundError as error:
            raise BadStore("the Steam library is not available") from error
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise Busy("another job is working on this game") from error
            yield
        finally:
            os.close(fd)

    def open_job(self, game: Game) -> OpenJob:
        """Start or continue a job: tidy up, check, and read the state.

        A killed worker may have written a line or a name without flushing it.
        All of it is flushed here, so what the job reads and then relies on to
        delete files cannot be undone by a power cut.
        """
        self.clean()
        manifest = self.read_manifest()
        folder = install_folder(game)
        if (manifest["appid"], manifest["install_dir"]) != (game.appid, folder.name):
            raise BadStore("the store belongs to another game")
        clean_parts(folder, manifest)
        with suppress(FileNotFoundError):
            with open(self.path / JOURNAL, "rb+") as journal:
                os.fsync(journal.fileno())
        self._fsync_folders()
        return OpenJob(manifest, folder, self.verified())

    # Manifest

    @full_disk_as_no_space()
    def write_manifest(self, manifest: dict) -> None:
        """Write the manifest in one step, creating the store if needed.

        A piece's offset is its place in the chunk. Its sha256 is None: it is
        not known yet, and is recorded in the chunk's verified event.
        """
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
            if event["event"] == "verified":
                if not (
                    isinstance(event.get("chunk"), str)
                    and isinstance(event.get("piece_hashes"), list)
                    and _is_count(event.get("compressed_size"))
                ):
                    raise BadStore("the journal has a damaged verified event")
                verified[event["chunk"]] = event
            elif event["event"] == "dropped":
                verified.pop(event.get("chunk"), None)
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
        SHA-256 hashes. That can come after some blocks, so nothing may be
        relied on until the iteration finishes.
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
        """Remove unfinished files and half-removed stores of this game."""
        with suppress(FileNotFoundError):
            for name in os.listdir(self.path):
                if TEMPORARY_NAME.fullmatch(name):
                    os.unlink(self.path / name)
        trash = re.compile(re.escape(self.path.name) + r"\.trash-[0-9a-f]{16}")
        with suppress(FileNotFoundError):
            for name in os.listdir(self.path.parent):
                if trash.fullmatch(name):
                    shutil.rmtree(self.path.parent / name, ignore_errors=True)

    def remove(self) -> None:
        """Remove the whole store. It stops being one in a single step."""
        trash = self.path.with_name(
            f"{self.path.name}.trash-{secrets.token_hex(8)}"
        )
        os.rename(self.path, trash)
        fsync_folder(self.path.parent)
        shutil.rmtree(trash, ignore_errors=True)


def missing_files(store: Store, manifest: dict, folder: Path, verified: dict) -> list:
    """The manifest's files that are not in the game's folder.

    Raises Damaged if one of them cannot be given back from good chunks. Both
    jobs must call this before they delete anything.
    """
    missing = []
    for file in manifest["files"]:
        try:
            os.lstat(resolve_inside(folder, file["path"]))
        except FileNotFoundError:
            for piece in file["pieces"]:
                if not store.is_good(piece["chunk"], verified):
                    raise Damaged(piece["chunk"]) from None
            missing.append(file)
    return missing


def _end_of_last_line(journal: BinaryIO) -> int:
    size = journal.seek(0, os.SEEK_END)
    if size == 0:
        return 0
    journal.seek(size - 1)
    if journal.read(1) == b"\n":
        return size
    journal.seek(0)
    return journal.read().rfind(b"\n") + 1

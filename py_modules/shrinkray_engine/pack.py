"""Compressing: turn a game's files into chunks, then delete the files.

The job is a loop over the manifest that can be killed and run again at any
moment. For each chunk, in this order:

1. write it under a temporary name and flush it
2. journal "dropped" if an older version of it was trusted
3. rename it, and flush the folder
4. decompress it and compare every piece with the hash of the original
5. journal "verified"
6. delete each original whose chunks are now all good, and journal "deleted"

Before steps 2 and 6, the files must still be the ones that were read, in this
chunk and in every other chunk that holds a part of them.
"""

import hashlib
import os
import shutil
import stat
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Optional

from .manifest import VERSION, Piece, chunk_pieces
from .methods import BLOCK, METHODS, Method, compress, find_tool
from .model import (
    AlreadyPacked,
    BadInput,
    BadStore,
    Damaged,
    EngineError,
    FileEntry,
    Game,
    NoSpace,
    SourceChanged,
)
from .paths import (
    fsync_folder,
    game_parents,
    install_folder,
    is_original,
    resolve_inside,
)
from .store import (
    MANIFEST,
    Store,
    full_disk_as_no_space,
    missing_files,
    store_dir,
)

CHUNK_SIZE = 512 * 1024 * 1024

Progress = Callable[[int, int], None]
ShouldStop = Callable[[], bool]


@dataclass(frozen=True)
class PackResult:
    """The byte counts cover the chunks that are finished."""

    completed: bool
    original_bytes: int
    compressed_bytes: int


@full_disk_as_no_space()
def pack(
    game: Game,
    files: list[FileEntry],
    method: Method,
    bin_dir: Optional[Path],
    progress: Progress,
    should_stop: ShouldStop,
    chunk_size: int = CHUNK_SIZE,
    expected_ratio: float = 1.0,
) -> PackResult:
    """Compress the given files of a game and delete them.

    The caller chooses the files; pack does not judge whether one could be a
    save. Progress is told (bytes done, bytes in total). When should_stop
    returns true the job ends after the current chunk with completed=False,
    and continue_pack finishes it. It also does so after any error, once the
    cause is gone.
    """
    _check_input(files, method, chunk_size)
    find_tool(method.tool, bin_dir)
    folder = install_folder(game)
    store = Store(store_dir(game))
    with store.lock():
        _check_unused(store)
        manifest = _plan(game, folder.name, files, method, chunk_size)
        originals = _Originals(folder)
        for file in manifest["files"]:
            if originals.find(file) is None:
                raise SourceChanged(f"{file['path']} is gone")
        needed = max(chunk_size, expected_ratio * max(f.size for f in files))
        free = shutil.disk_usage(store.path.parent).free
        if free < needed:
            raise NoSpace(f"{needed:.0f} bytes must be free, but only {free} are")
        store.write_manifest(manifest)
        return _Packer(store, game, bin_dir, progress).run(should_stop)


@full_disk_as_no_space()
def continue_pack(
    game: Game,
    bin_dir: Optional[Path],
    progress: Progress,
    should_stop: ShouldStop,
) -> PackResult:
    """Finish an interrupted pack, or compress again what a restore gave back."""
    store = Store(store_dir(game))
    with store.lock():
        return _Packer(store, game, bin_dir, progress).run(should_stop)


def _check_input(files: list, method: Method, chunk_size: int) -> None:
    if not files:
        raise BadInput("there are no files to compress")
    if method.id not in METHODS:
        raise BadInput(f"unknown method {method.id!r}")
    if chunk_size < 1:
        raise BadInput(f"the chunk size cannot be {chunk_size}")
    paths = set()
    for file in files:
        if file.size < 1:
            raise BadInput(f"{file.path!r} is empty and cannot be compressed")
        if file.path in paths:
            raise BadInput(f"{file.path!r} is listed twice")
        paths.add(file.path)


def _check_unused(store: Store) -> None:
    """Raise unless there is no store, or only the start of one.

    The manifest is complete before anything else is written. So a folder
    without one, holding nothing but unfinished files, is from a crash before
    any chunk, and can be used. With anything else in it, something other than
    a crash took the manifest away, and what is left may be the only copy of
    the game's files: it is not touched.
    """
    store.clean()
    try:
        names = os.listdir(store.path)
    except FileNotFoundError:
        return
    if MANIFEST in names:
        store.read_manifest()
        raise AlreadyPacked("this game already has compressed files")
    if names:
        raise BadStore("there are compressed files without a manifest")


def _plan(
    game: Game,
    folder_name: str,
    files: list,
    method: Method,
    chunk_size: int,
) -> dict:
    """Build the manifest, giving every byte its place in a chunk.

    A file is only split if it is larger than a chunk, so that restoring a
    small file never needs two chunks.
    """
    number = 0
    used = 0
    planned = []
    for file in files:
        if used and file.size > chunk_size - used:
            number, used = number + 1, 0
        pieces = []
        left = file.size
        while left:
            if used == chunk_size:
                number, used = number + 1, 0
            length = min(left, chunk_size - used)
            pieces.append(
                {
                    "chunk": f"{number:05d}.{method.ext}",
                    "offset": used,
                    "length": length,
                    "sha256": None,
                }
            )
            used += length
            left -= length
        planned.append(
            {
                "path": file.path,
                "size": file.size,
                "mode": stat.S_IMODE(file.mode),
                "mtime_ns": file.mtime_ns,
                "pieces": pieces,
            }
        )
    return {
        "version": VERSION,
        "appid": game.appid,
        "name": game.name,
        "install_dir": folder_name,
        "method": method.id,
        "files": planned,
    }


class _Packer:
    """One run of the job. The store's lock must be held."""

    def __init__(
        self, store: Store, game: Game, bin_dir: Optional[Path], progress: Progress
    ):
        job = store.open_job(game)
        self.store = store
        self.bin_dir = bin_dir
        self.progress = progress
        self.manifest = job.manifest
        self.folder = job.folder
        self.verified = job.verified
        self.originals = _Originals(job.folder)
        self.method = METHODS[job.manifest["method"]]
        self.chunks = chunk_pieces(job.manifest)
        self.total = sum(file["size"] for file in job.manifest["files"])
        self.places = {}  # path -> [(chunk, number of the piece in it, piece)]
        for chunk, pieces in self.chunks.items():
            for number, piece in enumerate(pieces):
                self.places.setdefault(piece.file["path"], []).append(
                    (chunk, number, piece)
                )

    def run(self, should_stop: ShouldStop) -> PackResult:
        self._check_start()
        self.store.append({"event": "started", "job": "pack"})
        original = compressed = 0
        for chunk, pieces in self.chunks.items():
            if should_stop():
                return PackResult(False, original, compressed)
            if self.store.is_good(chunk, self.verified):
                self._check_present(chunk)
            else:
                self._make_chunk(chunk, original)
            original += sum(piece.length for piece in pieces)
            compressed += self.verified[chunk]["compressed_size"]
            self.progress(original, self.total)
            for piece in pieces:
                self._delete_if_packed(piece.file)
        self._check_end()
        for parent in game_parents(self.folder, self.manifest):
            fsync_folder(parent)
        self.store.append({"event": "done", "job": "pack"})
        return PackResult(True, original, compressed)

    def _check_start(self) -> None:
        """Look at everything before changing anything."""
        for chunk, pieces in self.chunks.items():
            event = self.verified.get(chunk)
            if event is not None and len(event["piece_hashes"]) != len(pieces):
                raise Damaged(chunk)
        missing_files(self.store, self.manifest, self.folder, self.verified)
        for file in self.manifest["files"]:
            self.originals.find(file)

    def _check_end(self) -> None:
        """Raise unless good chunks have replaced every original."""
        for chunk in self.chunks:
            if not self.store.is_good(chunk, self.verified):
                raise Damaged(chunk)
        for file in self.manifest["files"]:
            if self.originals.find(file) is not None:
                raise SourceChanged(f"{file['path']} came back during the job")

    def _check_present(self, chunk: str) -> None:
        """Compare a chunk from an earlier run with the files still there."""
        hashes = self.verified[chunk]["piece_hashes"]
        for piece, sha256 in zip(self.chunks[chunk], hashes):
            if self.originals.find(piece.file) is not None:
                self.originals.check(piece, sha256)

    def _check_good_pieces(self, file: dict) -> None:
        """Raise SourceChanged unless a file matches what good chunks hold of it."""
        for chunk, number, piece in self.places[file["path"]]:
            if self.store.is_good(chunk, self.verified):
                sha256 = self.verified[chunk]["piece_hashes"][number]
                self.originals.check(piece, sha256)

    def _make_chunk(self, chunk: str, done_before: int) -> None:
        """Write and verify one chunk. After an error, no file of it is left."""
        pieces = self.chunks[chunk]
        path = self.store.chunk_path(chunk)
        temporary = self.store.temporary()
        hashes = []
        try:
            blocks = self._read_pieces(pieces, hashes, done_before)
            size = compress(self.method, blocks, temporary, self.bin_dir)
            for piece in pieces:
                self._check_good_pieces(piece.file)
            for piece in pieces:
                self.originals.check_unchanged(piece)
            if chunk in self.verified:
                # From here on, the old event must not vouch for the new file.
                self.store.append({"event": "dropped", "chunk": chunk})
                del self.verified[chunk]
            os.replace(temporary, path)
        except (EngineError, OSError):
            _discard(temporary)
            raise
        event = {
            "event": "verified",
            "chunk": chunk,
            "piece_hashes": hashes,
            "compressed_size": size,
        }
        try:
            fsync_folder(self.store.path)
            _forget_cached(path)
            lengths = [piece.length for piece in pieces]
            for _ in self.store.read_chunk(
                chunk, lengths, hashes, self.method, self.bin_dir
            ):
                pass
            self.store.append(event)
        except (EngineError, OSError):
            _discard(path)
            raise
        self.verified[chunk] = event

    def _read_pieces(self, pieces: list, hashes: list, done: int) -> Iterator[bytes]:
        """Yield the pieces' bytes back to back, adding each one's hash to hashes."""
        for piece in pieces:
            digest = hashlib.sha256()
            for block in self.originals.read(piece):
                digest.update(block)
                yield block
                done += len(block)
                self.progress(done, self.total)
            hashes.append(digest.hexdigest())

    def _delete_if_packed(self, file: dict) -> None:
        """Delete an original if it is entirely in good chunks."""
        if not all(
            self.store.is_good(piece["chunk"], self.verified)
            for piece in file["pieces"]
        ):
            return
        found = self.originals.find(file)
        if found is None:
            return
        self._check_good_pieces(file)
        if self.originals.find(file) != found:
            raise SourceChanged(f"{file['path']} changed during the job")
        os.unlink(resolve_inside(self.folder, file["path"]))
        self.store.append({"event": "deleted", "path": file["path"]})


class _Originals:
    """The game's files, and what this run knows of each of their pieces.

    Size and mtime alone can't show that a file is the one read before: both
    can be set back. So for every piece read, this keeps the file's identity,
    which includes its inode and ctime. A piece read from another identity, or
    in an earlier run, is only accepted after hashing it again.
    """

    def __init__(self, folder: Path):
        self.folder = folder
        self.seen = {}  # (path, offset in the file) -> identity

    def find(self, file: dict) -> Optional[tuple]:
        """A file's identity, or None if it is not there.

        Raises SourceChanged if it does not match the manifest.
        """
        try:
            info = os.lstat(resolve_inside(self.folder, file["path"]))
        except FileNotFoundError:
            return None
        if not is_original(info, file):
            raise SourceChanged(f"{file['path']} changed since it was scanned")
        return _identity(info)

    def read(self, piece: Piece) -> Iterator[bytes]:
        """Yield a piece's bytes. Only check_unchanged makes them trustworthy."""
        path = piece.file["path"]
        found = self.find(piece.file)
        if found is None:
            raise SourceChanged(f"{path} is gone")
        left = piece.length
        with open(resolve_inside(self.folder, path), "rb") as source:
            if _identity(os.fstat(source.fileno())) != found:
                raise SourceChanged(f"{path} was replaced while it was opened")
            source.seek(piece.file_offset)
            while left:
                block = source.read(min(left, BLOCK))
                if not block:
                    raise SourceChanged(f"{path} became shorter")
                left -= len(block)
                yield block
        self.seen[path, piece.file_offset] = found

    def check_unchanged(self, piece: Piece) -> None:
        """Raise SourceChanged if the file was touched since the piece was read."""
        path = piece.file["path"]
        if self.find(piece.file) != self.seen[path, piece.file_offset]:
            raise SourceChanged(f"{path} changed while it was read")

    def check(self, piece: Piece, sha256: str) -> None:
        """Raise SourceChanged unless the file holds the piece with this hash."""
        path = piece.file["path"]
        if self.seen.get((path, piece.file_offset)) == self.find(piece.file):
            return
        digest = hashlib.sha256()
        for block in self.read(piece):
            digest.update(block)
        self.check_unchanged(piece)
        if digest.hexdigest() != sha256:
            raise SourceChanged(f"{path} is not the file that was compressed")


def _identity(info: os.stat_result) -> tuple:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _forget_cached(path: Path) -> None:
    """Have the check read the drive itself, not the copy still in memory."""
    if hasattr(os, "posix_fadvise"):
        with open(path, "rb") as chunk:
            os.posix_fadvise(chunk.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)


def _discard(path: Path) -> None:
    with suppress(OSError):
        os.unlink(path)

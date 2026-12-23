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

"verified" from an earlier run is not enough to delete a file: the chunk may
have been damaged since. If files of such a chunk are there, it is decompressed
and compared again first. If it is damaged, it is made again when all its files
are there. Otherwise the job stops, and the chunk stays.
"""

import hashlib
import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Optional

from .manifest import VERSION, Piece, chunk_pieces, file_places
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
    discard,
    flush_folders,
    fsync_folder,
    game_parents,
    identity,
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
OnRead = Optional[Callable[[int], None]]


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
        return continue_locked_pack(store, game, bin_dir, progress, should_stop)


def continue_locked_pack(
    store: Store,
    game: Game,
    bin_dir: Optional[Path],
    progress: Progress,
    should_stop: ShouldStop,
) -> PackResult:
    """continue_pack for a caller that already holds the store's lock."""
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
        self.places = file_places(self.chunks)
        self.checked = set()  # chunks that were decompressed in this run
        self.shown = 0  # the progress told so far

    def run(self, should_stop: ShouldStop) -> PackResult:
        self._check_start()
        self.store.append({"event": "started", "job": "pack"})
        original = compressed = 0
        for chunk, pieces in self.chunks.items():
            if should_stop():
                return PackResult(False, original, compressed)
            if not self._is_sound(chunk, original):
                if not self._compare_other_chunks(chunk, should_stop):
                    return PackResult(False, original, compressed)
                self._make_chunk(chunk, original)
            original += sum(piece.length for piece in pieces)
            compressed += self.verified[chunk]["compressed_size"]
            self._show(original)
            for piece in pieces:
                # Only at a file's last chunk, so that each chunk of a big
                # file is compared in its own turn, and stops are noticed.
                if self.places[piece.file["path"]][-1][0] == chunk:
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

    def _show(self, done: int) -> None:
        """Tell the progress. It stands still while something is done again."""
        self.shown = max(self.shown, done)
        self.progress(self.shown, self.total)

    def _decompress(self, chunk: str, hashes: list) -> Iterator[bytes]:
        """Read a chunk from the drive. Raises Damaged on any difference."""
        _forget_cached(self.store.chunk_path(chunk))
        lengths = [piece.length for piece in self.chunks[chunk]]
        for _, block in self.store.read_chunk(
            chunk, lengths, hashes, self.method, self.bin_dir
        ):
            yield block

    def _is_sound(self, chunk: str, done_before: int) -> bool:
        """Whether a chunk from an earlier run can stay as it is.

        If files of it are there, they must match it, and it is decompressed
        again before anything relies on it. A damaged chunk can only be made
        again if all its files are there. Otherwise this raises Damaged.
        """
        if not self.store.is_good(chunk, self.verified):
            return False
        pieces = self.chunks[chunk]
        hashes = self.verified[chunk]["piece_hashes"]
        there = [
            (piece, sha256)
            for piece, sha256 in zip(pieces, hashes)
            if self.originals.find(piece.file) is not None
        ]
        if not there:
            return True
        size = sum(piece.length for piece in pieces)
        work = size + sum(piece.length for piece, _ in there)
        worked = 0

        def advance(count: int) -> None:
            nonlocal worked
            worked += count
            self._show(done_before + size * worked // work)

        for piece, sha256 in there:
            self.originals.check(piece, sha256, advance)
        try:
            for block in self._decompress(chunk, hashes):
                advance(len(block))
        except Damaged:
            if len(there) < len(pieces):
                raise
            # This may be a passing error, and the chunk the only copy that is
            # on disk for sure. So the files must be, before it is dropped.
            self._flush_originals(pieces)
            return False
        self.checked.add(chunk)
        return True

    def _flush_originals(self, pieces: list) -> None:
        for piece in pieces:
            path = resolve_inside(self.folder, piece.file["path"])
            with open(path, "rb") as original:
                os.fsync(original.fileno())
        flush_folders(self.folder, self.manifest)

    def _compare_other_chunks(self, chunk: str, should_stop: ShouldStop) -> bool:
        """Compare a chunk's files with their pieces in other good chunks.

        Making the chunk needs this. It can take long for a big file, so it is
        done here, piece by piece. Returns False if the job was stopped.
        """
        for piece in self.chunks[chunk]:
            for other, number, part in self.places[piece.file["path"]]:
                if (
                    other == chunk
                    or not self.store.is_good(other, self.verified)
                    or self.originals.was_read(part)
                ):
                    continue
                if should_stop():
                    return False
                self.originals.check(
                    part,
                    self.verified[other]["piece_hashes"][number],
                    lambda count: self._show(self.shown),
                )
        return True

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
                self._compare_with_old(chunk, hashes)
                # From here on, the old event must not vouch for the new file.
                self.store.append({"event": "dropped", "chunk": chunk})
                del self.verified[chunk]
            os.replace(temporary, path)
        except (EngineError, OSError):
            discard(temporary)
            raise
        event = {
            "event": "verified",
            "chunk": chunk,
            "piece_hashes": hashes,
            "compressed_size": size,
        }
        try:
            fsync_folder(self.store.path)
            for _ in self._decompress(chunk, hashes):
                pass
            self.store.append(event)
        except (EngineError, OSError):
            discard(path)
            raise
        self.verified[chunk] = event
        self.checked.add(chunk)

    def _compare_with_old(self, chunk: str, hashes: list) -> None:
        """Raise SourceChanged unless a new chunk holds what the old one did."""
        old = self.verified[chunk]["piece_hashes"]
        for piece, new_hash, old_hash in zip(self.chunks[chunk], hashes, old):
            if new_hash != old_hash:
                path = piece.file["path"]
                raise SourceChanged(f"{path} is not the file that was compressed")

    def _read_pieces(self, pieces: list, hashes: list, done: int) -> Iterator[bytes]:
        """Yield the pieces' bytes back to back, adding each one's hash to hashes."""
        for piece in pieces:
            digest = hashlib.sha256()
            for block in self.originals.read(piece):
                digest.update(block)
                yield block
                done += len(block)
                self._show(done)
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
        if any(piece["chunk"] not in self.checked for piece in file["pieces"]):
            raise SourceChanged(f"{file['path']} came back during the job")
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
        return identity(info)

    def read(self, piece: Piece) -> Iterator[bytes]:
        """Yield a piece's bytes. Only check_unchanged makes them trustworthy."""
        path = piece.file["path"]
        found = self.find(piece.file)
        if found is None:
            raise SourceChanged(f"{path} is gone")
        left = piece.length
        with open(resolve_inside(self.folder, path), "rb") as source:
            if identity(os.fstat(source.fileno())) != found:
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

    def was_read(self, piece: Piece) -> bool:
        """Whether this run read the piece from the file as it is now."""
        seen = self.seen.get((piece.file["path"], piece.file_offset))
        return seen is not None and seen == self.find(piece.file)

    def check(self, piece: Piece, sha256: str, on_read: OnRead = None) -> None:
        """Raise SourceChanged unless the file holds the piece with this hash."""
        path = piece.file["path"]
        if self.was_read(piece):
            return
        digest = hashlib.sha256()
        for block in self.read(piece):
            digest.update(block)
            if on_read is not None:
                on_read(len(block))
        self.check_unchanged(piece)
        if digest.hexdigest() != sha256:
            raise SourceChanged(f"{path} is not the file that was compressed")


def _forget_cached(path: Path) -> None:
    """Have the check read the drive itself, not the copy still in memory."""
    if hasattr(os, "posix_fadvise"):
        with open(path, "rb") as chunk:
            os.posix_fadvise(chunk.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)

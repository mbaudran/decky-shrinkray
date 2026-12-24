"""Compressing: turn a game's files into chunks, then delete the files.

The job is a loop over the manifest that can be killed and run again at any
moment. First of all it writes the restore kit (kit.py), so that nothing is ever
deleted without one. For each chunk, in this order:

1. write it under a temporary name and flush it
2. journal "dropped" if an older version of it was trusted
3. rename it, and flush the folder
4. decompress it and compare every piece with the hash of the original
5. journal "verified"
6. delete each original whose chunks are now all good

Before steps 2 and 6, the files must still be the ones that were read, in this
chunk and in every other chunk that holds a part of them.

"verified" from an earlier run is not enough to delete a file: the chunk may
have been damaged since. If files of such a chunk are there, it is decompressed
and compared again first. If it is damaged, it is made again when all its files
are there. Otherwise the job stops, and the chunk stays.
"""

import hashlib
import math
import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Optional, Sequence

from .control import Progress, ShouldStop, StopCheck, Stopped
from .kit import install_restore_kit, kit_size
from .manifest import (
    VERSION,
    Piece,
    chunk_pieces,
    file_places,
    is_archive_id,
    new_archive_id,
)
from .methods import BLOCK, METHODS, Method, compress, find_tool
from .model import (
    AlreadyPacked,
    BadInput,
    BadStore,
    ChangeReason,
    Damaged,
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
    RESTORE_KIT,
    Store,
    check_missing_files,
    only_engine_errors,
    store_dir,
)

CHUNK_SIZE = 512 * 1024 * 1024

OnRead = Callable[[int], None]


@dataclass(frozen=True)
class PackResult:
    """The byte counts cover the chunks that are finished."""

    completed: bool
    original_bytes: int
    compressed_bytes: int


@only_engine_errors()
def pack(
    game: Game,
    files: list[FileEntry],
    method: Method,
    bin_dir: Optional[Path],
    progress: Progress,
    should_stop: ShouldStop,
    chunk_size: int = CHUNK_SIZE,
    expected_ratio: float = 1.0,
    archive_id: Optional[str] = None,
) -> PackResult:
    """Compress the given files of a game and delete them.

    The caller chooses the files; pack does not judge whether one could be a
    save. Files that scan.py chose must have gone through its check_files. One
    that was touched since then raises SourceChanged, and is kept.

    progress and should_stop work as control.py tells; blocking inside progress
    pauses the job. When should_stop returns true, the chunk that is not
    finished is thrown away and the job ends with completed=False, and
    continue_pack finishes it. It also does so after any error, once the cause
    is gone.

    archive_id is one from new_archive_id, for a caller that has to know it
    before there is an archive. Without it, pack makes one.
    """
    if archive_id is None:
        archive_id = new_archive_id()
    elif not is_archive_id(archive_id):
        raise BadInput(f"{archive_id!r} is no archive id")
    check_input(files, method, chunk_size)
    for file in files:
        if file.sha1s and file.inode is None:
            raise BadInput(f"the content of {file.path!r} has not been checked")
    find_tool(method.tool, bin_dir)
    folder = install_folder(game)
    store = Store(store_dir(game))
    with store.lock():
        _check_unused(store)
        manifest = plan(game, folder.name, files, method, chunk_size)
        manifest["id"] = archive_id
        originals = Originals(folder, files)
        for file in manifest["files"]:
            if originals.find(file) is None:
                raise SourceChanged(file["path"], ChangeReason.MISSING)
        needed = room_to_begin(files, expected_ratio, chunk_size)
        needed += kit_size(store, manifest, bin_dir)
        free = shutil.disk_usage(store.path.parent).free
        if free < needed:
            raise NoSpace(needed, free)
        store.write_manifest(manifest)
        return _Packer(store, game, bin_dir, progress, should_stop, files).run()


@only_engine_errors()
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
    return _Packer(store, game, bin_dir, progress, should_stop).run()


def room_to_begin(
    files: list, expected_ratio: float = 1.0, chunk_size: int = CHUNK_SIZE
) -> int:
    """The free bytes that pack asks for, not counting the small restore kit.

    With it, a caller can refuse before a long check_files instead of after it.
    """
    largest = max(file.size for file in files)
    return max(chunk_size, math.ceil(expected_ratio * largest))


def check_input(files: list, method: Method, chunk_size: int) -> None:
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
    without one, holding nothing but unfinished files or a restore kit, has no
    game data, and can be used. With anything else in it, something other than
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
    if set(names) - {RESTORE_KIT}:
        raise BadStore("there are compressed files without a manifest")


def plan(
    game: Game,
    folder_name: str,
    files: list,
    method: Method,
    chunk_size: int,
) -> dict:
    """Build the manifest, all but its id, giving every byte its place in a chunk.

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
        self,
        store: Store,
        game: Game,
        bin_dir: Optional[Path],
        progress: Progress,
        should_stop: ShouldStop,
        files: Sequence[FileEntry] = (),
    ):
        job = store.open_job(game)
        self.store = store
        self.bin_dir = bin_dir
        self.progress = progress
        self.stop = StopCheck(should_stop)
        self.manifest = job.manifest
        self.folder = job.folder
        self.verified = job.verified
        self.originals = Originals(job.folder, files)
        self.method = METHODS[job.manifest["method"]]
        self.chunks = chunk_pieces(job.manifest)
        self.total = sum(file["size"] for file in job.manifest["files"])
        self.places = file_places(self.chunks)
        self.checked = set()  # chunks that were decompressed in this run
        self.shown = 0  # the progress told so far
        self.original = 0  # bytes in the chunks that are finished
        self.compressed = 0

    def run(self) -> PackResult:
        self._check_start()
        self.store.append({"event": "started", "job": "pack"})
        install_restore_kit(self.store, self.bin_dir)
        try:
            for chunk in self.chunks:
                self._pack_chunk(chunk)
        except Stopped:
            return PackResult(False, self.original, self.compressed)
        self._check_end()
        for parent in game_parents(self.folder, self.manifest):
            fsync_folder(parent)
        self.store.append({"event": "done", "job": "pack"})
        return PackResult(True, self.original, self.compressed)

    def _pack_chunk(self, chunk: str) -> None:
        self.stop.now()
        pieces = self.chunks[chunk]
        if not self._is_sound(chunk, self.original):
            self._compare_other_chunks(chunk)
            self._make_chunk(chunk, self.original)
        self.original += sum(piece.length for piece in pieces)
        self.compressed += self.verified[chunk]["compressed_size"]
        self._show(self.original)
        for piece in pieces:
            # Only at a file's last chunk, so that each chunk of a big file is
            # compared in its own turn.
            if self.places[piece.file["path"]][-1][0] == chunk:
                self._delete_if_packed(piece.file)

    def _check_start(self) -> None:
        """Look at everything before changing anything."""
        for chunk, pieces in self.chunks.items():
            event = self.verified.get(chunk)
            if event is not None and len(event["piece_hashes"]) != len(pieces):
                raise Damaged(chunk)
        check_missing_files(self.store, self.manifest, self.folder, self.verified)
        for file in self.manifest["files"]:
            self.originals.find(file)

    def _check_end(self) -> None:
        """Raise unless good chunks have replaced every original."""
        for chunk in self.chunks:
            if not self.store.is_good(chunk, self.verified):
                raise Damaged(chunk)
        for file in self.manifest["files"]:
            if self.originals.find(file) is not None:
                raise SourceChanged(file["path"], ChangeReason.CAME_BACK)

    def _show(self, done: int) -> None:
        """Tell the progress. It stands still while something is done again."""
        self.shown = max(self.shown, done)
        self.progress(self.shown, self.total)

    def _checked(self, count: int) -> None:
        """Let the caller pause or stop while something is only compared."""
        self._show(self.shown)
        self.stop.worked(count)

    def _wait(self) -> None:
        """The same while a compressor is busy."""
        self._show(self.shown)
        self.stop.now()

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
            self.stop.worked(count)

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

    def _compare_other_chunks(self, chunk: str) -> None:
        """Compare a chunk's files with their pieces in other good chunks.

        Making the chunk needs this. It can take long for a big file, so it is
        done here, piece by piece.
        """
        for piece in self.chunks[chunk]:
            for other, number, part in self.places[piece.file["path"]]:
                if (
                    other == chunk
                    or not self.store.is_good(other, self.verified)
                    or self.originals.was_read(part)
                ):
                    continue
                self.stop.now()
                sha256 = self.verified[other]["piece_hashes"][number]
                self.originals.check(part, sha256, self._checked)

    def _check_good_pieces(self, file: dict) -> None:
        """Raise SourceChanged unless a file matches what good chunks hold of it."""
        for chunk, number, piece in self.places[file["path"]]:
            if self.store.is_good(chunk, self.verified):
                sha256 = self.verified[chunk]["piece_hashes"][number]
                self.originals.check(piece, sha256, self._checked)

    def _make_chunk(self, chunk: str, done_before: int) -> None:
        """Write and verify one chunk. After an error or a stop, none of it is left."""
        pieces = self.chunks[chunk]
        path = self.store.chunk_path(chunk)
        temporary = self.store.temporary()
        hashes = []
        try:
            blocks = self._read_pieces(pieces, hashes, done_before)
            size = compress(
                self.method, blocks, temporary, self.bin_dir, self._wait
            )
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
        except Exception:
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
            for block in self._decompress(chunk, hashes):
                self._checked(len(block))
            self.store.append(event)
        except Exception:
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
                raise SourceChanged(path, ChangeReason.CONTENT)

    def _read_pieces(self, pieces: list, hashes: list, done: int) -> Iterator[bytes]:
        """Yield the pieces' bytes back to back, adding each one's hash to hashes."""
        for piece in pieces:
            digest = hashlib.sha256()
            for block in self.originals.read(piece):
                digest.update(block)
                yield block
                done += len(block)
                self._show(done)
                self.stop.worked(len(block))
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
            raise SourceChanged(file["path"], ChangeReason.CAME_BACK)
        self._check_good_pieces(file)
        now = self.originals.find(file)
        if now is None:
            raise SourceChanged(file["path"], ChangeReason.MISSING)
        if now != found:
            raise SourceChanged(file["path"], ChangeReason.UPDATED)
        os.unlink(resolve_inside(self.folder, file["path"]))


class Originals:
    """The game's files, and what this run knows of each of their pieces.

    Size and mtime alone can't show that a file is the one read before: both
    can be set back. So for every piece read, this keeps the file's identity,
    which includes its inode and ctime. A piece read from another identity, or
    in an earlier run, is only accepted after hashing it again.

    files are the entries the caller has of them. One whose content was checked
    must still have the inode and ctime it had then. The manifest does not hold
    these, because a restored file has others. So a later run can't compare them.
    """

    def __init__(self, folder: Path, files: Sequence[FileEntry] = ()):
        self.folder = folder
        self.checked = {
            file.path: (file.inode, file.ctime_ns)
            for file in files
            if file.inode is not None
        }
        self.seen = {}  # (path, offset in the file) -> identity

    def find(self, file: dict) -> Optional[tuple]:
        """A file's identity, or None if it is not there.

        Raises SourceChanged if it does not match the manifest, or was touched
        after its content was checked.
        """
        try:
            info = os.lstat(resolve_inside(self.folder, file["path"]))
        except FileNotFoundError:
            return None
        now = (info.st_ino, info.st_ctime_ns)
        if not is_original(info, file) or self.checked.get(file["path"], now) != now:
            raise SourceChanged(file["path"], ChangeReason.UPDATED)
        return identity(info)

    def read(
        self, piece: Piece, on_open: Callable[[int], None] = lambda fd: None
    ) -> Iterator[bytes]:
        """Yield a piece's bytes. Only check_unchanged makes them trustworthy.

        on_open gets the file descriptor before anything is read.
        """
        path = piece.file["path"]
        found = self.find(piece.file)
        if found is None:
            raise SourceChanged(path, ChangeReason.MISSING)
        left = piece.length
        try:
            source = open(resolve_inside(self.folder, path), "rb")
        except FileNotFoundError as error:
            raise SourceChanged(path, ChangeReason.MISSING) from error
        with source:
            if identity(os.fstat(source.fileno())) != found:
                raise SourceChanged(path, ChangeReason.UPDATED)
            on_open(source.fileno())
            source.seek(piece.file_offset)
            while left:
                block = source.read(min(left, BLOCK))
                if not block:
                    raise SourceChanged(path, ChangeReason.UPDATED)
                left -= len(block)
                yield block
        self.seen[path, piece.file_offset] = found

    def check_unchanged(self, piece: Piece) -> None:
        """Raise SourceChanged if the file was touched since the piece was read."""
        path = piece.file["path"]
        now = self.find(piece.file)
        if now is None:
            raise SourceChanged(path, ChangeReason.MISSING)
        if now != self.seen[path, piece.file_offset]:
            raise SourceChanged(path, ChangeReason.UPDATED)

    def was_read(self, piece: Piece) -> bool:
        """Whether this run read the piece from the file as it is now."""
        seen = self.seen.get((piece.file["path"], piece.file_offset))
        return seen is not None and seen == self.find(piece.file)

    def check(self, piece: Piece, sha256: str, on_read: OnRead) -> None:
        """Raise SourceChanged unless the file holds the piece with this hash."""
        path = piece.file["path"]
        if self.was_read(piece):
            return
        digest = hashlib.sha256()
        for block in self.read(piece):
            digest.update(block)
            on_read(len(block))
        self.check_unchanged(piece)
        if digest.hexdigest() != sha256:
            raise SourceChanged(path, ChangeReason.CONTENT)


def _forget_cached(path: Path) -> None:
    """Have the check read the drive itself, not the copy still in memory."""
    if hasattr(os, "posix_fadvise"):
        with open(path, "rb") as chunk:
            os.posix_fadvise(chunk.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)

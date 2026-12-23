"""Compressing: turn a game's files into chunks, then delete the files.

The job is a loop over the manifest that can be killed and run again at any
moment. For each chunk, in this order:

1. write it under a temporary name and flush it
2. journal "dropped" if an older version of it was trusted
3. rename it, and flush the folder
4. decompress it and compare every piece with the hash of the original
5. journal "verified"
6. delete each original whose chunks are now all good, after checking once
   more that it has not changed, and journal "deleted"
"""

import hashlib
import os
import shutil
import stat
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Optional

from .manifest import VERSION, check_manifest, chunk_pieces
from .methods import BLOCK, METHODS, Method, compress, find_tool
from .model import (
    AlreadyPacked,
    BadStore,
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
    OpenJob,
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
    if not files:
        raise EngineError("there are no files to compress")
    find_tool(method.tool, bin_dir)
    folder = install_folder(game)
    store = Store(store_dir(game))
    with store.lock():
        _check_unused(store)
        manifest = _plan(game, folder.name, files, method, chunk_size)
        check_manifest(manifest)
        for file in manifest["files"]:
            if not _is_present(folder, file):
                raise SourceChanged(f"{file['path']} is gone")
        needed = max(chunk_size, expected_ratio * max(f.size for f in files))
        free = shutil.disk_usage(store.path.parent).free
        if free < needed:
            raise NoSpace(f"{needed:.0f} bytes must be free, but only {free} are")
        store.write_manifest(manifest)
        return _run(store, game, bin_dir, progress, should_stop)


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
        return _run(store, game, bin_dir, progress, should_stop)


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


def _run(
    store: Store,
    game: Game,
    bin_dir: Optional[Path],
    progress: Progress,
    should_stop: ShouldStop,
) -> PackResult:
    job = store.open_job(game)
    method = METHODS[job.manifest["method"]]
    chunks = chunk_pieces(job.manifest)
    total = sum(file["size"] for file in job.manifest["files"])

    # Look at everything before changing anything.
    missing_files(store, job.manifest, job.folder, job.verified)
    for file in job.manifest["files"]:
        _is_present(job.folder, file)

    store.append({"event": "started", "job": "pack"})
    original = compressed = 0
    completed = True
    for chunk, pieces in chunks.items():
        if should_stop():
            completed = False
            break
        if not store.is_good(chunk, job.verified):
            _make_chunk(
                store,
                job,
                chunk,
                pieces,
                method,
                bin_dir,
                lambda done, base=original: progress(base + done, total),
            )
        original += sum(piece.length for piece in pieces)
        compressed += job.verified[chunk]["compressed_size"]
        progress(original, total)
        _delete_originals(store, job, [piece.file for piece in pieces])

    if completed:
        for parent in game_parents(job.folder, job.manifest):
            fsync_folder(parent)
        store.append({"event": "done", "job": "pack"})
    return PackResult(completed, original, compressed)


def _make_chunk(
    store: Store,
    job: OpenJob,
    chunk: str,
    pieces: list,
    method: Method,
    bin_dir: Optional[Path],
    progress: Callable[[int], None],
) -> None:
    """Write and verify one chunk. After an error, no file of it is left."""
    path = store.chunk_path(chunk)
    temporary = store.temporary()
    hashes = []
    try:
        blocks = _read_originals(job.folder, pieces, hashes, progress)
        size = compress(method, blocks, temporary, bin_dir)
        if chunk in job.verified:
            # From here on, the old event must not vouch for the new file.
            store.append({"event": "dropped", "chunk": chunk})
            del job.verified[chunk]
        os.replace(temporary, path)
    except (EngineError, OSError):
        _discard(temporary)
        raise
    try:
        fsync_folder(store.path)
        _forget_cached(path)
        lengths = [piece.length for piece in pieces]
        for _ in store.read_chunk(chunk, lengths, hashes, method, bin_dir):
            pass
        event = {
            "event": "verified",
            "chunk": chunk,
            "piece_hashes": hashes,
            "compressed_size": size,
        }
        store.append(event)
    except (EngineError, OSError):
        _discard(path)
        raise
    job.verified[chunk] = event


def _read_originals(
    folder: Path, pieces: list, hashes: list, progress: Callable[[int], None]
) -> Iterator[bytes]:
    """Yield the pieces' bytes back to back, adding each one's hash to hashes."""
    done = 0
    for piece in pieces:
        path = resolve_inside(folder, piece.file["path"])
        if not _is_present(folder, piece.file):
            raise SourceChanged(f"{piece.file['path']} is gone")
        digest = hashlib.sha256()
        left = piece.length
        with open(path, "rb") as source:
            source.seek(piece.file_offset)
            while left:
                block = source.read(min(left, BLOCK))
                if not block:
                    raise SourceChanged(f"{piece.file['path']} became shorter")
                digest.update(block)
                left -= len(block)
                yield block
                done += len(block)
                progress(done)
        hashes.append(digest.hexdigest())


def _delete_originals(store: Store, job: OpenJob, files: list) -> None:
    """Delete those of the files that are entirely in good chunks."""
    for file in files:
        if not all(
            store.is_good(piece["chunk"], job.verified) for piece in file["pieces"]
        ):
            continue
        if _is_present(job.folder, file):
            os.unlink(resolve_inside(job.folder, file["path"]))
            store.append({"event": "deleted", "path": file["path"]})


def _is_present(folder: Path, file: dict) -> bool:
    """False if a file is not there. Raises SourceChanged if it is not the same."""
    try:
        info = os.lstat(resolve_inside(folder, file["path"]))
    except FileNotFoundError:
        return False
    if not is_original(info, file):
        raise SourceChanged(f"{file['path']} changed since it was scanned")
    return True


def _forget_cached(path: Path) -> None:
    """Have the check read the drive itself, not the copy still in memory."""
    if hasattr(os, "posix_fadvise"):
        with open(path, "rb") as chunk:
            os.posix_fadvise(chunk.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)


def _discard(path: Path) -> None:
    with suppress(OSError):
        os.unlink(path)

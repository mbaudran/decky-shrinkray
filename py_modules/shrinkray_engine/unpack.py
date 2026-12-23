"""Restoring: put a game's files back from its chunks, then delete the chunks.

The job is a loop over the manifest that can be killed and run again at any
moment. Everything is looked at before anything is changed. A file that is
there may be:

- the original, by its content: it is accepted. If no good chunk holds a part
  of it, there is nothing to lose, and its size and mtime are enough
- another file, while good chunks hold the whole original: a Conflict, and the
  job does not start
- another file, and the original can no longer be given back: it is the only
  copy, so it is kept exactly as it is, and journaled as "kept"

Only a file that is back lets go of its chunks. So nothing the job deletes can
turn a Conflict into a kept file. Then, for each chunk (from the last one to the
first if the compression never finished, see space.py), in this order:

1. accept the files that are already there: flush them, then correct mode and
   mtime, which make a file count as the original, and flush again
2. write each missing file under a temporary name beside its place, checking
   every piece against the hash of the original
3. once a file is complete, set its mode and mtime, flush it, give it its real
   name without replacing anything, and flush the folder
4. for each chunk whose files are now all back, journal "dropped", then delete

When no chunk is left, it journals "done" and removes the store. A damaged
chunk only holds back the files in it: the others are restored, then Damaged is
raised. The chunks of files that are not back all stay.
"""

import errno
import hashlib
import os
import shutil
import stat
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .control import OnKept, Progress, ShouldStop, StopCheck, Stopped
from .manifest import Piece, chunk_pieces, file_places
from .methods import BLOCK, METHODS, find_tool
from .model import (
    ChangeReason,
    Conflict,
    Damaged,
    Game,
    NoSpace,
    SourceChanged,
    UnsafePath,
)
from .paths import (
    discard,
    flush_folders,
    fsync_folder,
    identity,
    is_original,
    part_path,
    resolve_inside,
)
from .space import (
    bad_chunks,
    sort_out,
    space_for,
    space_to_turn_back,
    turning_back_order,
    turns_back_a_pack,
)
from .store import Store, only_engine_errors, store_dir

LINKS_UNSUPPORTED = (
    errno.EPERM,
    errno.ENOTSUP,
    errno.EOPNOTSUPP,
    errno.ENOSYS,
    errno.EMLINK,
)


@only_engine_errors()
def unpack(
    game: Game,
    bin_dir: Optional[Path],
    progress: Progress,
    should_stop: ShouldStop,
    on_kept: Optional[OnKept] = None,
) -> bool:
    """Give a game its files back and remove its store.

    progress and should_stop work as control.py tells; blocking inside progress
    pauses the job. When should_stop returns true, files that are not complete
    are thrown away and the job returns False. Calling unpack again finishes
    it, as it does after any error once the cause is gone.

    on_kept is told the path of each file that is not the original but stays,
    because the original can't be given back. A later run tells it again.

    Damaged is raised after restoring every file that can be. Once the other
    files are back some other way, such as Steam's verify, unpack finishes.
    """
    store = Store(store_dir(game))
    with store.lock():
        return unpack_locked(store, game, bin_dir, progress, should_stop, on_kept)


def unpack_locked(
    store: Store,
    game: Game,
    bin_dir: Optional[Path],
    progress: Progress,
    should_stop: ShouldStop,
    on_kept: Optional[OnKept] = None,
) -> bool:
    """unpack for a caller that already holds the store's lock."""
    unpacker = _Unpacker(store, game, bin_dir, progress, should_stop)
    try:
        unpacker.run(on_kept)
    except Stopped:
        return False
    finally:
        unpacker.discard_parts()
    return True


@dataclass
class _Part:
    """A file being written under its temporary name."""

    path: Path
    fd: int
    left: int  # bytes that are not yet written and checked


class _Unpacker:
    """One run of the job. The store's lock must be held."""

    def __init__(
        self,
        store: Store,
        game: Game,
        bin_dir: Optional[Path],
        progress: Progress,
        should_stop: ShouldStop,
    ):
        job = store.open_job(game, folder_may_be_missing=True)
        self.store = store
        self.bin_dir = bin_dir
        self.progress = progress
        self.stop = StopCheck(should_stop)
        self.manifest = job.manifest
        self.folder = job.folder
        self.verified = job.verified
        self.method = METHODS[job.manifest["method"]]
        self.chunks = chunk_pieces(job.manifest)
        self.places = file_places(self.chunks)
        self.order = list(self.chunks)
        self.total = sum(file["size"] for file in job.manifest["files"])
        self.done = 0
        self.found = {}  # path -> identity of a file that was already there
        self.touched = []  # those of them with another mtime, or another link
        self.kept = []  # other files, whose originals can't be given back
        self.bad = set()  # chunks known to be missing or damaged
        self.causes = {}  # damaged chunk -> the error behind it, or None
        self.lost = set()  # paths of missing files that can't be given back
        self.back = {}  # path -> identity of a file that is safely in place
        self.parts = {}  # path -> _Part
        self.flushed = set()  # folders whose names are known to be on disk

    def run(self, on_kept: Optional[OnKept]) -> None:
        self._check_start()
        self.store.append({"event": "started", "job": "unpack"})
        # First of all, because without this folder a pack can't continue.
        self._make_folders(self.folder)
        # A killed run, or Steam, may have made a folder or named a file without
        # flushing it. A chunk may be deleted on the strength of that name.
        try:
            self.flushed |= flush_folders(self.folder, self.manifest)
        except UnsafePath as error:
            raise SourceChanged(error.path, ChangeReason.UPDATED) from error
        # A pack refuses files with another mtime. So these don't wait for the
        # turn of their chunk, nor for a stop: after this, the job can be undone.
        for file in self.touched:
            self._accept(file)
        for file in self.kept:
            self._keep(file)
            if on_kept is not None:
                on_kept(file["path"])
        waiting = []  # chunks that were read, but have files not yet back
        for chunk in self.order:
            self.stop.now()
            self._bring_back(chunk)
            waiting.append(chunk)
            waiting = [chunk for chunk in waiting if not self._drop_if_done(chunk)]
        if waiting:
            raise self._damaged(waiting)
        self.store.append({"event": "done", "job": "unpack"})
        self.store.remove()

    def discard_parts(self) -> None:
        """Remove what is unfinished. It is never the only copy of anything."""
        for path in list(self.parts):
            self._discard_part(path)

    def _discard_part(self, path: str) -> None:
        part = self.parts.pop(path)
        os.close(part.fd)
        discard(part.path)

    # Before anything is changed

    def _check_start(self) -> None:
        """Look at everything before changing anything."""
        self.bad = bad_chunks(self.store, self.chunks, self.verified)
        missing = self._find_files()
        to_restore, lost = sort_out(missing, self.bad)
        self.lost = {file["path"] for file in lost}
        turns_back = turns_back_a_pack(self.store.events())
        if turns_back:
            absent = {file["path"] for file in missing}
            self.order = turning_back_order(self.chunks, absent)
        if not to_restore:
            return
        find_tool(self.method.tool, self.bin_dir)
        if turns_back:
            needed = space_to_turn_back(self.store, self.manifest, to_restore, lost)
        else:
            needed = space_for(self.manifest, to_restore, lost, self.verified)
        free = shutil.disk_usage(self.store.path).free
        if free < needed:
            raise NoSpace(needed, free)

    def _find_files(self) -> list:
        """Judge the files that are there, and return those that are not.

        Raises Conflict if a file is not the original while good chunks hold
        all of the original.
        """
        hashes = {
            event["chunk"]: event["piece_hashes"]
            for event in self.store.events()
            if event["event"] == "verified"
        }
        conflicts = []
        missing = []
        for file in self.manifest["files"]:
            path = file["path"]
            try:
                target = resolve_inside(self.folder, path)
                info = os.lstat(target)
            except FileNotFoundError:
                missing.append(file)
                continue
            except UnsafePath:
                conflicts.append(path)
                continue
            self.found[path] = identity(info)
            if is_original(info, file):
                # Size and mtime can be the same for other content. Before a
                # good chunk is given up for the file, it has to match.
                if not self._is_in_good_chunks(file, any):
                    continue
                if self._has_content(target, info, file, hashes):
                    continue
            elif self._has_whole_content(target, info, file, hashes):
                self.touched.append(file)
                continue
            if self._is_in_good_chunks(file, all):
                conflicts.append(path)
            else:
                self.kept.append(file)
        if conflicts:
            raise Conflict(conflicts)
        return missing

    def _is_in_good_chunks(self, file: dict, any_or_all) -> bool:
        """Whether any piece, or all pieces, of a file are in good chunks.

        This is not "no piece is in self.bad": a chunk whose event is odd may
        still hold the original, so then the file must not count as the only
        copy.
        """
        return any_or_all(
            self.store.is_good(piece["chunk"], self.verified)
            for piece in file["pieces"]
        )

    def _known_pieces(self, file: dict, hashes: dict) -> list:
        """The pieces of a file whose hash is known, as [(piece, hash)].

        The hashes of a dropped chunk still tell what was in it. A piece that
        was never in a verified chunk has no hash.
        """
        return [
            (piece, hashes[chunk][number])
            for chunk, number, piece in self.places[file["path"]]
            if len(hashes.get(chunk, ())) == len(self.chunks[chunk])
        ]

    def _has_whole_content(
        self, target: Path, info: os.stat_result, file: dict, hashes: dict
    ) -> bool:
        """Whether a file is known to have all of the original's bytes."""
        return (
            stat.S_ISREG(info.st_mode)
            and info.st_size == file["size"]
            and len(self._known_pieces(file, hashes)) == len(file["pieces"])
            and self._has_content(target, info, file, hashes)
        )

    def _has_content(
        self, target: Path, info: os.stat_result, file: dict, hashes: dict
    ) -> bool:
        """Whether a file has the original's bytes, as far as they are known."""
        try:
            fd = _open_there(target, file["path"])
        except PermissionError:
            return False
        with open(fd, "rb") as source:
            if identity(os.fstat(fd)) != identity(info):
                return False
            for piece, sha256 in self._known_pieces(file, hashes):
                if self._hash_piece(source, piece) != sha256:
                    return False
        return True

    def _hash_piece(self, source, piece: Piece) -> str:
        digest = hashlib.sha256()
        source.seek(piece.file_offset)
        left = piece.length
        while left and (block := source.read(min(left, BLOCK))):
            digest.update(block)
            left -= len(block)
            self._advance(0)
            self.stop.worked(len(block))
        return digest.hexdigest()

    # Folders

    def _make_folders(self, folder: Path) -> None:
        """Create a folder and those above it, up to steamapps, and flush them."""
        steamapps = self.store.path.parent.parent
        current = steamapps
        for name in folder.relative_to(steamapps).parts:
            parent, current = current, current / name
            try:
                os.mkdir(current)
            except FileExistsError:
                # Whoever made it may not have flushed its name.
                if current in self.flushed:
                    continue
            fsync_folder(parent)
            self.flushed.add(current)

    def _target(self, file: dict) -> Path:
        try:
            return resolve_inside(self.folder, file["path"])
        except UnsafePath as error:
            raise Conflict([file["path"]]) from error

    # Files

    def _bring_back(self, chunk: str) -> None:
        """Put back every file that is complete with this chunk.

        If the chunk is damaged, the files in it that are not back are lost,
        together with what other chunks gave of them.
        """
        wanted = False
        for piece in self.chunks[chunk]:
            path = piece.file["path"]
            if path in self.back or path in self.lost:
                continue
            if path in self.found:
                self._accept(piece.file)
            else:
                wanted = True
        if not wanted:
            return
        try:
            self._read(chunk)
        except Damaged as error:
            self.bad.add(chunk)
            self.causes[chunk] = error.__cause__
            for piece in self.chunks[chunk]:
                path = piece.file["path"]
                if path not in self.back:
                    self.lost.add(path)
                    if path in self.parts:
                        self._discard_part(path)

    def _damaged(self, waiting: list) -> Damaged:
        """The error for chunks that must stay, with the files they wait for."""
        waiting = [chunk for chunk in self.chunks if chunk in waiting]
        chunks = [
            chunk
            for chunk in waiting
            if chunk in self.bad
            and any(piece.file["path"] in self.lost for piece in self.chunks[chunk])
        ]
        files = [
            file["path"]
            for file in self.manifest["files"]
            if file["path"] not in self.back
        ]
        chunks = chunks or waiting
        damaged = Damaged(chunks[0], chunks, files)
        causes = [self.causes[chunk] for chunk in chunks if self.causes.get(chunk)]
        damaged.__cause__ = causes[0] if causes else None
        return damaged

    def _keep(self, file: dict) -> None:
        """Leave a file as it is, and let go of what is left of its original."""
        path = file["path"]
        self.back[path] = self.found[path]
        self.store.append({"event": "kept", "path": path})
        self._advance(file["size"])

    def _accept(self, file: dict) -> None:
        """Make sure of a file that was already there, without rewriting it."""
        path = file["path"]
        target = self._target(file)
        try:
            fd = _open_there(target, path)
        except PermissionError:
            # Nobody may read it, but it is the original by size and mtime.
            os.sync()
            self.back[path] = self.found[path]
        else:
            try:
                info = os.fstat(fd)
                if identity(info) != self.found[path]:
                    raise SourceChanged(path, ChangeReason.UPDATED)
                # Its content first. With the original's mtime it is trusted
                # without looking, so a power cut must not find it hollow.
                os.fsync(fd)
                mode = stat.S_IMODE(file["mode"])
                has_mode = stat.S_IMODE(info.st_mode) == mode
                has_mtime = info.st_mtime_ns == file["mtime_ns"]
                if not has_mode:
                    os.fchmod(fd, mode)
                if not has_mtime:
                    os.utime(fd, ns=(info.st_atime_ns, file["mtime_ns"]))
                if not (has_mode and has_mtime):
                    os.fsync(fd)
                self.back[path] = identity(os.fstat(fd))
            finally:
                os.close(fd)
        self._advance(file["size"])

    def _read(self, chunk: str) -> None:
        """Decompress a chunk into the files that are missing."""
        pieces = self.chunks[chunk]
        blocks = self.store.read_chunk(
            chunk,
            [piece.length for piece in pieces],
            self.verified[chunk]["piece_hashes"],
            self.method,
            self.bin_dir,
        )
        current = None
        with closing(blocks):
            for number, block in blocks:
                if number != current:
                    # The hash of the piece before this one has been checked.
                    if current is not None:
                        self._finish_piece(pieces[current])
                    current = number
                    piece = pieces[number]
                    offset = piece.file_offset
                    part = self._part(piece.file)
                if part is not None:
                    _write(part.fd, block, offset)
                    offset += len(block)
                self._advance(len(block) if part is not None else 0)
                self.stop.worked(len(block))
        self._finish_piece(pieces[current])

    def _part(self, file: dict) -> Optional[_Part]:
        """The unfinished file to write to, or None if none is wanted."""
        path = file["path"]
        if path in self.back or path in self.lost:
            return None
        if path not in self.parts:
            target = self._target(file)
            self._make_folders(target.parent)
            part = part_path(target)
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            self.parts[path] = _Part(part, fd, file["size"])
        return self.parts[path]

    def _finish_piece(self, piece: Piece) -> None:
        part = self.parts.get(piece.file["path"])
        if part is None:
            return
        part.left -= piece.length
        if part.left == 0:
            self._publish(piece.file, part)

    def _publish(self, file: dict, part: _Part) -> None:
        """Give a complete and checked file its real name."""
        path = file["path"]
        os.fchmod(part.fd, stat.S_IMODE(file["mode"]))
        os.utime(part.fd, ns=(file["mtime_ns"], file["mtime_ns"]))
        os.fsync(part.fd)
        target = self._target(file)
        try:
            _rename_new(part.path, target)
        except FileExistsError as error:
            raise Conflict([path]) from error
        fsync_folder(target.parent)
        self.back[path] = identity(os.fstat(part.fd))
        os.close(self.parts.pop(path).fd)

    def _advance(self, count: int) -> None:
        self.done += count
        self.progress(self.done, self.total)

    # Chunks

    def _drop_if_done(self, chunk: str) -> bool:
        """Delete a chunk if every file with a piece in it is back."""
        files = [piece.file for piece in self.chunks[chunk]]
        if not all(file["path"] in self.back for file in files):
            return False
        for file in files:
            try:
                now = identity(os.lstat(self._target(file)))
            except FileNotFoundError:
                raise SourceChanged(file["path"], ChangeReason.MISSING) from None
            if now != self.back[file["path"]]:
                raise SourceChanged(file["path"], ChangeReason.UPDATED)
        if chunk in self.verified:
            self.store.append({"event": "dropped", "chunk": chunk})
            del self.verified[chunk]
        try:
            os.unlink(self.store.chunk_path(chunk))
        except FileNotFoundError:
            pass  # never made, or deleted by a run that was interrupted
        return True


def _open_there(target: Path, path: str) -> int:
    """Open a file that was there a moment ago."""
    try:
        return os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError as error:
        raise SourceChanged(path, ChangeReason.MISSING) from error
    except OSError as error:
        if error.errno != errno.ELOOP:
            raise
        raise SourceChanged(path, ChangeReason.UPDATED) from error


def _write(fd: int, block, offset: int) -> None:
    rest = memoryview(block)
    while rest:
        written = os.pwrite(fd, rest, offset)
        rest = rest[written:]
        offset += written


def _rename_new(part: Path, target: Path) -> None:
    """Rename a file, or raise FileExistsError if the new name is taken.

    Between the two steps the file has both names. If the job is killed there,
    the next one removes the temporary name before it looks at the files.
    """
    try:
        os.link(part, target)
    except OSError as error:
        if error.errno not in LINKS_UNSUPPORTED:
            raise
        # Something that takes the name between these two steps is replaced.
        # Without links there is no portable way to rule that out.
        if os.path.lexists(target):
            raise FileExistsError(errno.EEXIST, "already exists", target) from error
        os.rename(part, target)
    else:
        os.unlink(part)

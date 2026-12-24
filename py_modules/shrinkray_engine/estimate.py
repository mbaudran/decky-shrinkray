"""Estimates: what each method would save, and how long it would take.

A sample of the game is read from its drive, compressed and decompressed in
memory. From that, the drive's speed and the way the jobs cut a game into
chunks, the time follows. For each chunk:

    compress    read, and compress; for a slow method the slowest of the two
                then write and flush
                then the slowest of: read the chunk, decompress
    restore     the slowest of: read the chunk, decompress
                then write and flush the files

Before all that, check_files in scan.py reads the whole game once, and hashes it
meanwhile. The slowest of the two is added to the time to compress.

Hashing is part of compressing and decompressing, as it is in the jobs. One
thread reads, hashes and feeds the tool, and hardly anything fits in the pipe.
So a fast tool has nothing to do while that thread reads, and the times add up.
A slow one is still busy with what it has.

Writing is added, although it begins while a tool is still at work: what a job
writes mostly stays in memory until the flush at the end.

The slow methods get a small sample. The tools split their work into blocks, one
per thread, and such a sample is a single one of zstd's blocks. So the sample is
cut into smaller blocks, which keeps all threads busy, and the processor time is
counted instead of the time on the clock. SlowTool tells how that is turned into
the time of a real chunk.

An estimate only reads the game's files. It holds the game's lock, but makes no
store. Its test file on the drive has no name, so nothing is left of it.
"""

import errno
import fcntl
import hashlib
import math
import os
import shutil
import tempfile
import zlib
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from itertools import accumulate
from pathlib import Path
from time import perf_counter
from typing import BinaryIO, Callable, Iterable, Iterator, Optional

from .control import Progress, ShouldStop, StopCheck, Stopped
from .manifest import Piece
from .methods import BLOCK, METHODS, Method, compress_into, decompress_from
from .model import BadInput, ChangeReason, FileEntry, Game, SourceChanged
from .pack import CHUNK_SIZE, Originals, check_input, plan
from .paths import install_folder
from .store import Store, delete_trash, only_engine_errors, store_dir

MB = 1 << 20
SAMPLE_BLOCK = 4 * MB
WORTH_IT = 0.05  # of the whole game

WRITE_TEST = 64 * MB
WRITE_STEP = 8 * MB
WRITE_SECONDS = 2.0  # a slow card is not written to for longer
FLUSHES = 4
ROOM = 4  # the write test needs this many times its size to be free

PAUSE = 0.25  # seconds; a caller that takes longer has paused the estimate
TRIES = 3
GOLDEN = 0.618034
GLANCES = 8
GLANCE = 32 << 10


@dataclass(frozen=True)
class SlowTool:
    """How a slow method's tool works on a real chunk.

    block is how much one thread takes at a time. Within it, the tool looks for
    repetitions much further back than it can in a block of the sample. That
    takes more processor time per byte. slower is how many times as much, as
    measured with whole chunks of mixed data.

    For the same reason, a real chunk also gets smaller than the sample tells.
    That is not corrected, so the savings come out too low: by about 2 to 3
    points of a hundred on real files, and about 8 on a set with many duplicate
    files.
    """

    block: int
    slower: float
    small_blocks: tuple  # the options that cut the sample into SAMPLE_BLOCKs


SLOW_TOOLS = {
    "strong": SlowTool(32 * MB, 1.7, ("--zstd=ovlog=1", "-B{size}")),
    "maximum": SlowTool(24 * MB, 1.4, ("--block-size={size}",)),
}


@dataclass(frozen=True)
class Estimate:
    """What a method would do to a game, compared with how it is now."""

    method: str
    saved_bytes: int
    compress_seconds: int
    restore_seconds: int


@only_engine_errors()
def estimate(
    game: Game,
    files: list[FileEntry],
    bin_dir: Optional[Path],
    progress: Progress,
    should_stop: ShouldStop,
    sample_bytes: int = 256 * MB,
    slow_sample_bytes: int = 32 * MB,
) -> Optional[list[Estimate]]:
    """Estimate every method, in the order of METHODS, or None when stopped.

    files is what candidate_files gives. progress and should_stop work as
    control.py tells; the bytes are those of the samples, each time they are
    worked on. The sample is held in memory.
    """
    if sample_bytes < 1 or slow_sample_bytes < 1:
        raise BadInput("a sample cannot be empty")
    folder = install_folder(game)
    if not files:
        return [Estimate(method, 0, 0, 0) for method in METHODS]
    check_input(files, METHODS["fast"], CHUNK_SIZE)
    with _lock_if_there_is_room(Store(store_dir(game))):
        job = _Estimator(
            game, files, bin_dir, progress, should_stop, sample_bytes, slow_sample_bytes
        )
        try:
            return job.run(folder)
        except Stopped:
            return None


def worth_it(estimates: list[Estimate], total: int) -> bool:
    """Whether the best method saves enough of a game of this size."""
    best = max((each.saved_bytes for each in estimates), default=0)
    return best > 0 and best >= WORTH_IT * total


@contextmanager
def _lock_if_there_is_room(store: Store) -> Iterator[None]:
    """Hold the game's lock, unless the drive is too full to make one.

    A full drive is when estimates are wanted most. Without the lock, a job that
    finds room after all can begin meanwhile. That only harms the estimate,
    which stops when a file changes.
    """
    with ExitStack() as held:
        try:
            held.enter_context(store.lock())
        except OSError as error:
            if error.errno not in (errno.ENOSPC, errno.EDQUOT):
                raise
            held.enter_context(store.library_missing_first())
        yield


@dataclass(frozen=True)
class _Drive:
    """Seconds per byte, and per flush of something small."""

    read: float
    write: float
    flush: float


@dataclass(frozen=True)
class _Speed:
    """How long a tool takes: to start, and for each byte of original data.

    With a block size, a thread takes byte seconds for each byte of its block,
    and as many blocks as there are workers are done at once.
    """

    start: float
    byte: float
    block: int = 0
    workers: int = 1

    def seconds(self, size: int) -> float:
        return self.start + self.byte * self._longest_thread(size)

    def _longest_thread(self, size: int) -> int:
        """The bytes that the busiest thread gets."""
        if not self.block:
            return size
        blocks, rest = divmod(size, self.block)
        rounds, more = divmod(blocks, self.workers)
        return rounds * self.block + (self.block if more else rest)


class _Estimator:
    """One estimate. The files are only read."""

    def __init__(
        self,
        game: Game,
        files: list,
        bin_dir: Optional[Path],
        progress: Progress,
        should_stop: ShouldStop,
        sample_bytes: int = SAMPLE_BLOCK,
        slow_sample_bytes: int = SAMPLE_BLOCK,
    ):
        self.game = game
        self.files = files
        self.store = Store(store_dir(game))
        self.bin_dir = bin_dir
        self.progress = progress
        self.stop = StopCheck(should_stop)
        self.sample_bytes = sample_bytes
        self.slow_sample_bytes = slow_sample_bytes
        self.total = 0
        self.done = 0
        self.shown = 0
        self.away = 0.0  # seconds spent in the caller's functions
        self.longest_away = 0.0

    def run(self, folder: Path) -> list:
        delete_trash(self.store.path.parent, self.store.path.name)
        manifest = plan(self.game, folder.name, self.files, METHODS["fast"], CHUNK_SIZE)
        files = manifest["files"]
        originals = Originals(folder)
        _check_files(originals, files)

        places = _choose_sample(files, self.sample_bytes)
        size = sum(piece.length for pieces in places for piece in pieces)
        slow = len(SLOW_TOOLS)
        slow_size = min(size, max(SAMPLE_BLOCK, self.slow_sample_bytes))
        # Each method compresses and decompresses its sample. The small one is
        # compressed once more, with Balanced.
        self.total = size + 2 * size * (len(METHODS) - slow)
        self.total += slow_size * (2 * slow + 1)

        sample, read = self._read(originals, places)
        slow_sample = _most_alike(sample, self.slow_sample_bytes)
        drive = self._measure_drive(read)

        chunks = {}
        for file in files:
            for piece in file["pieces"]:
                chunks[piece["chunk"]] = chunks.get(piece["chunk"], 0) + piece["length"]
        all_bytes = sum(chunks.values())
        check = all_bytes * max(drive.read, _sha1_seconds(sample))
        tried = self._try_all(sample, slow_sample)
        estimates = []
        for method in METHODS.values():
            ratio, *speeds = tried[method.id]
            compress, restore = _job_seconds(
                chunks.values(), len(files), ratio, drive, *speeds
            )
            estimates.append(
                Estimate(
                    method.id,
                    max(0, int(all_bytes * (1 - ratio))),
                    math.ceil(check + compress) or 1,
                    math.ceil(restore) or 1,
                )
            )
        for pieces in places:
            for piece in pieces:
                originals.check_unchanged(piece)
        _check_files(originals, files)
        self.done = self.total
        self._tell()
        return estimates

    # Following, pausing and stopping

    def advance(self, count: int) -> None:
        self.done += count
        self._call(lambda: (self._tell(), self.stop.worked(count)))

    def _wait(self) -> None:
        self._call(lambda: (self._tell(), self.stop.now()))

    def _tell(self) -> None:
        self.shown = max(self.shown, min(self.done, self.total))
        self.progress(self.shown, self.total)

    def _call(self, caller: Callable) -> None:
        start = perf_counter()
        try:
            caller()
        finally:
            away = perf_counter() - start
            self.away += away
            self.longest_away = max(self.longest_away, away)

    def timed(self, work: Callable) -> tuple:
        """(what work returns, the seconds it took without the caller's part).

        While a caller blocks, a tool or the drive goes on with what it has, so
        the time would come out too short. After a pause it is measured again.
        """
        done = self.done
        for _ in range(TRIES):
            self.done = done
            self.longest_away = 0.0
            away = self.away
            start = perf_counter()
            result = work()
            seconds = perf_counter() - start - (self.away - away)
            if self.longest_away < PAUSE:
                break
        return result, max(0.0, seconds)

    # The drive

    def _read(self, originals: Originals, places: list) -> tuple:
        """The sample, and the seconds that reading a byte takes."""
        sample = []
        seconds = 0.0
        size = 0
        for pieces in places:
            self.stop.now()
            blocks = []
            for piece in pieces:
                reading = originals.read(piece, lambda fd: _skip_cache(fd, piece))
                while True:
                    start = perf_counter()
                    block = next(reading, None)
                    seconds += perf_counter() - start
                    if block is None:
                        break
                    blocks.append(block)
                    size += len(block)
                    self.advance(len(block))
            sample.append(b"".join(blocks))
        return sample, seconds / size

    def _measure_drive(self, read: float) -> _Drive:
        self.stop.now()
        try:
            if shutil.disk_usage(self.game.library).free >= ROOM * WRITE_TEST:
                with self.store.nameless_file() as file:
                    (write, flush), _ = self.timed(lambda: self._write(file))
                    return _Drive(read, write, flush)
        except OSError:
            pass  # it filled up, or it is gone, which is found out at the end
        return _guess_drive(read)

    def _write(self, file: BinaryIO) -> tuple:
        """The seconds for writing a byte, and for flushing something small."""
        # Noise, because some drives and file systems compress.
        noise = os.urandom(min(BLOCK, WRITE_TEST))
        file.seek(0)
        written = 0
        seconds = 0.0
        while written < WRITE_TEST and seconds < WRITE_SECONDS:
            step = 0
            start = perf_counter()
            while step < min(WRITE_STEP, WRITE_TEST):
                _write_all(file, noise)
                step += len(noise)
            os.fsync(file.fileno())
            seconds += perf_counter() - start
            written += step
            self._wait()
        start = perf_counter()
        for _ in range(FLUSHES):
            _write_all(file, noise[:4096])
            os.fsync(file.fileno())
        return seconds / written, (perf_counter() - start) / FLUSHES

    # The tools

    def _try_all(self, sample: list, slow_sample: list) -> dict:
        """Map each method to its ratio, and its _Speed each way."""
        size = sum(map(len, sample))
        tried = {}
        for method in METHODS.values():
            if method.id not in SLOW_TOOLS:
                packed, *speeds = self._try(method, sample)
                tried[method.id] = (packed / size, *speeds)
        # The small sample only tells how much better than Balanced a slow
        # method is. The large sample knows the game.
        ratio = tried["balanced"][0]
        with _memory_file() as out:
            balanced = self._compress(METHODS["balanced"], slow_sample, out)
        for method in METHODS.values():
            if method.id in SLOW_TOOLS:
                packed, *speeds = self._try_slow(method, slow_sample)
                tried[method.id] = (ratio * packed / balanced, *speeds)
        return tried

    def _try(self, method: Method, sample: list) -> tuple:
        """The compressed size, and the _Speed of compressing and decompressing."""
        self.stop.now()
        start, start_back = self._start_times(method)
        size = sum(map(len, sample))
        with _memory_file() as out:
            packed, seconds = self.timed(lambda: self._compress(method, sample, out))
            _, back = self.timed(lambda: self._decompress(method, out))
        return (
            packed,
            _Speed(start, max(0.0, seconds - start) / size),
            _Speed(start_back, max(0.0, back - start_back) / size),
        )

    def _try_slow(self, method: Method, sample: list) -> tuple:
        """The same for a method that SLOW_TOOLS tells about."""
        self.stop.now()
        tool = SLOW_TOOLS[method.id]
        workers = _workers(method.tool)
        options = [text.format(size=SAMPLE_BLOCK) for text in tool.small_blocks]
        start, start_back = self._start_times(method)
        size = sum(map(len, sample))

        def compress() -> tuple:
            before = _tools_processor_time()
            packed = self._compress(method, sample, out, options)
            return packed, _tools_processor_time() - before

        with _memory_file() as out:
            (packed, busy), seconds = self.timed(compress)
            _, back = self.timed(lambda: self._decompress(method, out))
        # The clock can't show less than the threads needed. If it does, other
        # tools of this process were counted, or fewer threads than thought.
        each_thread = min(busy, max(0.0, seconds - start) * workers) / size
        return (
            packed,
            _Speed(start, each_thread * tool.slower, tool.block, workers),
            _Speed(start_back, max(0.0, back - start_back) / size),
        )

    def _start_times(self, method: Method) -> tuple:
        """The seconds a tool takes for next to nothing, each way.

        The first time, it may have to come from the drive. So not that one.
        """
        there, back = [], []
        for _ in range(2):
            with _memory_file() as out:
                start = perf_counter()
                compress_into(method, [b"\0"], out, self.bin_dir)
                there.append(perf_counter() - start)
                out.seek(0)
                start = perf_counter()
                for _ in decompress_from(method, out, self.bin_dir):
                    pass
                back.append(perf_counter() - start)
        return min(there), min(back)

    def _compress(
        self, method: Method, sample: list, out: BinaryIO, options: list = ()
    ) -> int:
        """Compress as pack does it, with the hash, and return the size."""
        out.seek(0)
        out.truncate()
        digest = hashlib.sha256()

        def pieces() -> Iterator[memoryview]:
            for data in map(memoryview, sample):
                for offset in range(0, len(data), BLOCK):
                    block = data[offset : offset + BLOCK]
                    digest.update(block)
                    yield block
                    self.advance(len(block))

        compress_into(method, pieces(), out, self.bin_dir, self._wait, options)
        out.flush()
        return out.tell()

    def _decompress(self, method: Method, source: BinaryIO) -> None:
        """Decompress as both jobs do it, with the hash."""
        source.seek(0)
        digest = hashlib.sha256()
        for block in decompress_from(method, source, self.bin_dir):
            digest.update(block)
            self.advance(len(block))


def _job_seconds(
    chunks: Iterable[int],
    files: int,
    ratio: float,
    drive: _Drive,
    compress: _Speed,
    decompress: _Speed,
) -> tuple:
    """The seconds to compress, and to restore, chunks of these sizes.

    Decompressing is taken to go as fast as with the sample. For xz that is not
    quite so: it gives each thread one block, and those of a real chunk are
    larger and fewer than the threads can share evenly. So the time to restore
    with Maximum is rougher than the others.
    """
    packing = restoring = 0.0
    for size in chunks:
        packed = size * ratio
        back = max(drive.read * packed, decompress.seconds(size))
        if compress.block:
            packing += max(drive.read * size, compress.seconds(size))
        else:
            packing += drive.read * size + compress.seconds(size)
        # The folder and the journal are flushed for each chunk.
        packing += drive.write * packed + 2 * drive.flush + back
        restoring += back + drive.write * size + drive.flush
    # Each restored file is flushed by itself, and then its folder.
    return packing, restoring + 2 * files * drive.flush


def _choose_sample(files: list, sample_bytes: int) -> list:
    """Blocks spread evenly over all bytes of the files, as lists of Pieces.

    The files are taken as one long row, the way chunks hold them, so each gets
    its share, and a block can cover several small ones. Within its part of the
    row, a block's place varies, so that files of equal sizes can't fall in step
    with it. The same files always give the same blocks.
    """
    ends = list(accumulate(file["size"] for file in files))
    total = ends[-1]
    block = min(SAMPLE_BLOCK, sample_bytes)
    if total <= sample_bytes:
        starts = range(0, total, block)
    else:
        count = sample_bytes // block
        spare = total // count - block
        starts = [
            total * number // count + int((number + 1) * GOLDEN % 1 * spare)
            for number in range(count)
        ]
    blocks = []
    index = 0
    for start in starts:
        end = min(start + block, total)
        while ends[index] <= start:
            index += 1
        pieces = []
        at = index
        while start < end:
            offset = start - (ends[at] - files[at]["size"])
            length = min(end, ends[at]) - start
            pieces.append(Piece(files[at], offset, length))
            start += length
            at += 1
        blocks.append(pieces)
    return blocks


def _most_alike(sample: list, wanted_bytes: int) -> list:
    """The part of a sample, of about this size, that is most like all of it.

    A few blocks can easily be of the wrong kind, and what can't be compressed
    also takes much less time. So the blocks are put in order of how well they
    seem to compress, and taken evenly from that.
    """
    count = max(1, wanted_bytes // SAMPLE_BLOCK)
    if count >= len(sample):
        return sample
    ranked = sorted(sample, key=_glance)
    return [ranked[(2 * n + 1) * len(ranked) // (2 * count)] for n in range(count)]


def _glance(data: bytes) -> float:
    """Roughly how well data compresses, from a few small parts of it."""
    step = max(1, len(data) // GLANCES)
    parts = b"".join(data[at : at + GLANCE] for at in range(0, len(data), step))
    return len(zlib.compress(parts, 1)) / len(parts)


def _check_files(originals: Originals, files: list) -> None:
    for file in files:
        if originals.find(file) is None:
            raise SourceChanged(file["path"], ChangeReason.MISSING)


def _skip_cache(fd: int, piece: Piece) -> None:
    """Have the drive itself read, not the memory, where that can be asked."""
    with suppress(OSError):
        if hasattr(os, "posix_fadvise"):
            where = piece.file_offset, piece.length
            os.posix_fadvise(fd, *where, os.POSIX_FADV_DONTNEED)
        elif hasattr(fcntl, "F_NOCACHE"):
            fcntl.fcntl(fd, fcntl.F_NOCACHE, 1)


def _sha1_seconds(sample: list) -> float:
    """The seconds that one thread takes to hash a byte.

    That takes so little time that anything else could get in between. So the
    fastest of a few times counts.
    """
    seconds = []
    for data in sample[:4]:
        start = perf_counter()
        hashlib.sha1(data, usedforsecurity=False)
        seconds.append((perf_counter() - start) / len(data))
    return min(seconds)


def _guess_drive(read: float) -> _Drive:
    """Writing that can't be tried: slower than reading, and never fast.

    A full drive writes slowly, and too long a time disappoints nobody.
    """
    return _Drive(read, write=max(3 * read, 1 / (200 * MB)), flush=0.01)


def _write_all(file: BinaryIO, data: bytes) -> None:
    rest = memoryview(data)
    while rest:
        rest = rest[file.write(rest) :]


@contextmanager
def _memory_file() -> Iterator[BinaryIO]:
    """A file for compressed samples, away from a drive that may be full."""
    if hasattr(os, "memfd_create"):
        file = os.fdopen(os.memfd_create("shrinkray"), "w+b")
    else:
        file = tempfile.TemporaryFile()
    with file:
        yield file


def _tools_processor_time() -> float:
    """The processor seconds of all tools of this process that have ended."""
    times = os.times()
    return times.children_user + times.children_system


def _workers(tool: str) -> int:
    """How many threads a tool starts with -T0.

    xz starts one for each logical processor, zstd one for each core.
    """
    if hasattr(os, "sched_getaffinity"):
        processors = len(os.sched_getaffinity(0))
    else:
        processors = os.cpu_count() or 1
    if tool == "zstd":
        with suppress(OSError):
            if Path("/sys/devices/system/cpu/smt/active").read_text().strip() == "1":
                processors //= 2
    return max(1, processors)

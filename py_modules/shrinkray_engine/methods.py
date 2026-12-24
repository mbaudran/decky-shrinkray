"""Compression methods, run through the command-line tools.

Data is streamed through pipes, so memory use does not grow with the input.
"""

import os
import select
import shutil
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable, Iterable, Iterator, Optional

from .model import EngineError, ToolFailed, ToolMissing

BLOCK = 1 << 20
STDERR_KEPT = 4096
CANNOT_RUN = (126, 127)  # how nice says that a tool is not there or not runnable
WAIT = 0.25  # seconds between two calls of on_wait

# Variables that would change how a tool runs. LD_LIBRARY_PATH is set by
# Decky's PyInstaller build and would make system tools load its libraries.
REMOVED_VARIABLES = (
    "LD_LIBRARY_PATH",
    "ZSTD_CLEVEL",
    "ZSTD_NBTHREADS",
    "XZ_OPT",
    "XZ_DEFAULTS",
    "LZ4_CLEVEL",
    "LZ4_NBWORKERS",
)

# -T0 means all threads. lz4 has no such option before 1.10, and from 1.10
# uses all threads by itself. lz4 and xz add a checksum without being asked.
COMPRESS_OPTIONS = {"zstd": ("-T0", "--check"), "xz": ("-T0",), "lz4": ()}
DECOMPRESS_OPTIONS = {"zstd": (), "xz": ("-T0",), "lz4": ()}


@dataclass(frozen=True)
class Method:
    id: str
    label: str
    tool: str
    level: int
    ext: str


METHODS = {
    method.id: method
    for method in (
        Method("fast", "Fast", "lz4", 1, "lz4"),
        Method("balanced", "Balanced (recommended)", "zstd", 3, "zst"),
        Method("strong", "Strong", "zstd", 19, "zst"),
        Method("maximum", "Maximum", "xz", 6, "xz"),
    )
}


def find_tool(name: str, bin_dir: Optional[Path]) -> Path:
    """Return the system's tool, or else the bundled one in bin_dir."""
    system = shutil.which(name)
    if system:
        return Path(system)
    if bin_dir is not None:
        bundled = Path(bin_dir) / name
        if bundled.is_file() and os.access(bundled, os.X_OK):
            return bundled
    raise ToolMissing(f"{name} is not installed")


def compress(
    method: Method,
    pieces: Iterable[bytes],
    dest: Path,
    bin_dir: Optional[Path],
    on_wait: Callable[[], None] = lambda: None,
) -> int:
    """Compress the pieces into dest, flush it to disk and return its size.

    on_wait is called every WAIT seconds while the tool is at work and takes no
    more input. If it raises, as if the pieces raise, the tool is ended.

    Errors writing dest, such as a full drive, are raised as OSError. After
    any error an incomplete dest may be left behind.
    """
    find_tool(method.tool, bin_dir)  # before dest is made or emptied
    with open(dest, "wb") as out:
        compress_into(method, pieces, out, bin_dir, on_wait)
        out.flush()
        os.fsync(out.fileno())
        return out.tell()


def compress_into(
    method: Method,
    pieces: Iterable[bytes],
    out: BinaryIO,
    bin_dir: Optional[Path],
    on_wait: Callable[[], None] = lambda: None,
    more_options: Iterable[str] = (),
) -> None:
    """compress into an open file, which is not flushed."""
    command = _command(
        method,
        bin_dir,
        f"-{method.level}",
        *COMPRESS_OPTIONS.get(method.tool, ()),
        *more_options,
    )
    with _running(method.tool, command, subprocess.PIPE) as (child, failure):
        write_errors = []
        writer = threading.Thread(target=_save_output, args=(child, out, write_errors))
        writer.start()
        try:
            all_taken = _feed(child.stdin, pieces, on_wait)
            while writer.is_alive():
                writer.join(WAIT)
                if writer.is_alive():
                    on_wait()
        except BaseException:
            child.kill()
            raise
        finally:
            writer.join()
        if write_errors:
            raise write_errors[0]
        if child.wait() != 0 or not all_taken:
            raise failure()


def decompress(
    method: Method, src: Path, bin_dir: Optional[Path]
) -> Iterator[bytes]:
    """Yield the original data of src in blocks.

    Nothing runs until the first block is asked for. ToolFailed can come
    after some blocks, so the data is only good if the iteration finishes.
    """
    find_tool(method.tool, bin_dir)
    with open(src, "rb") as source:
        if os.fstat(source.fileno()).st_size == 0:
            # lz4 takes this for valid empty data. No tool ever writes it.
            raise ToolFailed(f"{Path(src).name} is empty")
        yield from decompress_from(method, source, bin_dir)


def decompress_from(
    method: Method, source: BinaryIO, bin_dir: Optional[Path]
) -> Iterator[bytes]:
    """decompress an open file, from where it is positioned."""
    command = _command(
        method, bin_dir, "-d", *DECOMPRESS_OPTIONS.get(method.tool, ())
    )
    with _running(method.tool, command, source) as (child, failure):
        while block := child.stdout.read(BLOCK):
            yield block
        if child.wait() != 0:
            raise failure()


def _command(method: Method, bin_dir: Optional[Path], *options: str) -> list:
    # The tools only ever see pipes and open files, never a file name.
    tool = find_tool(method.tool, bin_dir)
    return ["nice", "-n", "10", str(tool), "-q", "-c", *options]


@contextmanager
def _running(tool: str, command: list, stdin):
    """Run a tool, and leave no process or open pipe behind.

    Yields the process and a function that builds the error to raise.
    """
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in REMOVED_VARIABLES
    }
    try:
        child = subprocess.Popen(
            command,
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            # Out of reach of a terminal's Ctrl+C. Blocking it is not enough:
            # xz unblocks it, and then ends as if the chunk were damaged.
            start_new_session=True,
        )
    except (FileNotFoundError, PermissionError) as error:
        raise ToolMissing(f"{tool} cannot be run: {error}") from error
    # stderr is read all along, so the tool can never block on a full pipe.
    messages = bytearray()
    reader = threading.Thread(target=_keep_tail, args=(child.stderr, messages))
    reader.start()

    def failure() -> EngineError:
        reader.join()
        text = messages.decode(errors="replace").strip()
        status = child.returncode
        if status in CANNOT_RUN:
            return ToolMissing(f"{tool} cannot be run: {text}")
        return ToolFailed(f"{tool} failed (exit {status}): {text}", status)

    try:
        yield child, failure
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()
        reader.join()
        for pipe in (child.stdin, child.stdout, child.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except BrokenPipeError:
                    pass  # unsent input for a process that has ended


def _feed(
    stdin: BinaryIO, pieces: Iterable[bytes], on_wait: Callable[[], None]
) -> bool:
    """Send every piece to the tool. False if it stopped reading early."""
    fd = stdin.fileno()
    os.set_blocking(fd, False)
    room = select.poll()
    room.register(fd, select.POLLOUT)
    for piece in pieces:
        rest = memoryview(piece)
        while rest:
            if not room.poll(WAIT * 1000):
                on_wait()
                continue
            try:
                rest = rest[os.write(fd, rest) :]
            except BlockingIOError:
                continue
            except BrokenPipeError:
                return False
    try:
        stdin.close()
    except BrokenPipeError:
        return False
    return True


def _save_output(child: subprocess.Popen, out: BinaryIO, errors: list) -> None:
    try:
        while block := child.stdout.read(BLOCK):
            out.write(block)
    except BaseException as error:
        errors.append(error)
        child.kill()


def _keep_tail(pipe: BinaryIO, tail: bytearray) -> None:
    while data := pipe.read1(STDERR_KEPT):
        tail += data
        del tail[:-STDERR_KEPT]

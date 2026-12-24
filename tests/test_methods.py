import errno
import gc
import os
import random
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from shrinkray_engine import methods
from shrinkray_engine.methods import (
    METHODS,
    Method,
    ToolFailed,
    ToolMissing,
    compress,
    decompress,
    find_tool,
)

MB = 1 << 20
METHOD_IDS = ["fast", "balanced", "strong", "maximum"]


def mixed_data(size=5 * MB):
    """Random, repetitive and zero blocks, the same on every run."""
    rng = random.Random(1)
    blocks = []
    for i in range(size // (64 * 1024)):
        kind = i % 3
        if kind == 0:
            blocks.append(bytes(rng.getrandbits(8) for _ in range(64 * 1024)))
        elif kind == 1:
            blocks.append(b"shrinkray " * 6553 + b"abcdef")
        else:
            blocks.append(bytes(64 * 1024))
    blocks.append(b"x" * (size % (64 * 1024)))
    return b"".join(blocks)


DATA = mixed_data()


def pieces_of(data, size=300_000):
    for start in range(0, len(data), size):
        yield data[start : start + size]


def restore(method, path):
    return b"".join(decompress(method, path, None))


@pytest.fixture
def children(monkeypatch):
    """Record every process the engine starts, to check none is left over."""
    started = []
    real_popen = subprocess.Popen

    def recording_popen(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        started.append(child)
        return child

    monkeypatch.setattr(methods.subprocess, "Popen", recording_popen)
    threads_before = threading.active_count()
    yield started
    gc.collect()
    for child in started:
        assert child.returncode is not None, "child was not reaped"
        for pipe in (child.stdin, child.stdout, child.stderr):
            assert pipe is None or pipe.closed, "pipe left open"
    assert threading.active_count() == threads_before


def fake_tool(monkeypatch, tmp_path, script):
    path = tmp_path / "faketool"
    path.write_text("#!/bin/sh\n" + script + "\n")
    path.chmod(0o755)
    monkeypatch.setattr(methods, "find_tool", lambda name, bin_dir: path)


def test_method_table():
    table = {m.id: (m.tool, m.level, m.label) for m in METHODS.values()}
    assert table == {
        "fast": ("lz4", 1, "Fast"),
        "balanced": ("zstd", 3, "Balanced (recommended)"),
        "strong": ("zstd", 19, "Strong"),
        "maximum": ("xz", 6, "Maximum"),
    }
    assert [METHODS[i].id for i in METHOD_IDS] == METHOD_IDS


@pytest.mark.parametrize("method_id", METHOD_IDS)
@pytest.mark.parametrize("name", ["data.chunk", '-a "b" é.chunk'])
def test_round_trip(method_id, name, tmp_path, monkeypatch, children):
    method = METHODS[method_id]
    monkeypatch.chdir(tmp_path)
    dest = Path(name)  # relative, so a leading dash would reach a tool as is

    size = compress(method, pieces_of(DATA), dest, None)

    assert size == dest.stat().st_size
    assert size < len(DATA)
    assert restore(method, dest) == DATA


@pytest.mark.parametrize("method_id", METHOD_IDS)
def test_empty_input_round_trips(method_id, tmp_path, children):
    method = METHODS[method_id]
    dest = tmp_path / "empty.chunk"

    assert compress(method, [], dest, None) > 0
    assert restore(method, dest) == b""


@pytest.mark.parametrize("method_id", METHOD_IDS)
@pytest.mark.parametrize("damage", ["flipped", "truncated"])
def test_damaged_chunk_is_noticed(method_id, damage, tmp_path, children):
    method = METHODS[method_id]
    dest = tmp_path / "data.chunk"
    compress(method, [DATA], dest, None)
    blob = bytearray(dest.read_bytes())
    if damage == "flipped":
        blob[len(blob) // 2] ^= 0xFF
    else:
        del blob[len(blob) // 2 :]
    dest.write_bytes(blob)

    try:
        result = restore(method, dest)
    except ToolFailed as error:
        assert str(error)
    else:
        assert result != DATA


@pytest.mark.parametrize("method_id", METHOD_IDS)
def test_empty_file_is_not_a_chunk(method_id, tmp_path, children):
    src = tmp_path / "cut.chunk"
    src.write_bytes(b"")
    with pytest.raises(ToolFailed, match="empty"):
        list(decompress(METHODS[method_id], src, None))


@pytest.mark.parametrize("method_id", METHOD_IDS)
def test_closing_the_iterator_early_ends_the_tool(method_id, tmp_path, children):
    method = METHODS[method_id]
    dest = tmp_path / "data.chunk"
    compress(method, [DATA], dest, None)

    stream = decompress(method, dest, None)
    assert DATA.startswith(next(stream))
    stream.close()

    assert len(children) == 2


def test_error_from_pieces_propagates_and_ends_the_tool(tmp_path, children):
    class Boom(Exception):
        pass

    def failing_pieces():
        yield DATA
        raise Boom

    with pytest.raises(Boom):
        compress(METHODS["balanced"], failing_pieces(), tmp_path / "c", None)


def test_broken_pipe_error_from_pieces_is_not_mistaken_for_the_tool(
    tmp_path, children
):
    def failing_pieces():
        yield b"abc"
        raise BrokenPipeError("source")

    with pytest.raises(BrokenPipeError, match="source"):
        compress(METHODS["balanced"], failing_pieces(), tmp_path / "c", None)


@pytest.mark.parametrize("status", [0, 3])
def test_tool_that_exits_early_raises_with_its_message(
    status, tmp_path, monkeypatch, children
):
    fake_tool(monkeypatch, tmp_path, f"echo 'out of luck' >&2\nexit {status}")

    with pytest.raises(ToolFailed, match="out of luck"):
        compress(METHODS["balanced"], [DATA], tmp_path / "c", None)


def test_noisy_stderr_does_not_deadlock(tmp_path, monkeypatch, children):
    fake_tool(
        monkeypatch,
        tmp_path,
        "i=0; while [ $i -lt 5000 ]; do"
        " echo 'warning warning warning warning' >&2; i=$((i+1)); done\n"
        "cat",
    )
    dest = tmp_path / "c"

    compress(METHODS["balanced"], [DATA], dest, None)

    assert restore(METHODS["balanced"], dest) == DATA


class FullDisk:
    """A destination file on a drive with no space left."""

    def __init__(self, path, mode):
        self._file = open(path, mode)

    def write(self, data):
        raise OSError(errno.ENOSPC, "No space left on device")

    def __getattr__(self, name):
        return getattr(self._file, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._file.close()


def test_full_disk_raises_os_error(tmp_path, monkeypatch, children):
    monkeypatch.setattr(methods, "open", FullDisk, raising=False)

    with pytest.raises(OSError) as caught:
        compress(METHODS["fast"], pieces_of(DATA), tmp_path / "c", None)

    assert caught.value.errno == errno.ENOSPC


def test_child_environment_and_priority(tmp_path, monkeypatch, children):
    removed = [
        "LD_LIBRARY_PATH",
        "ZSTD_CLEVEL",
        "ZSTD_NBTHREADS",
        "XZ_OPT",
        "XZ_DEFAULTS",
        "LZ4_CLEVEL",
        "LZ4_NBWORKERS",
    ]
    for name in removed:
        monkeypatch.setenv(name, "1")
    monkeypatch.setenv("SHRINKRAY_KEPT", "1")
    # Only the variables under test are printed, never the whole environment.
    fake_tool(
        monkeypatch,
        tmp_path,
        "cat >/dev/null\n"
        "env | cut -d= -f1 | grep -E '^(LD_|ZSTD|XZ|LZ4|SHRINKRAY)'\n"
        "echo NICE=$(ps -o ni= -p $$)",
    )
    dest = tmp_path / "c"

    compress(METHODS["balanced"], [], dest, None)

    lines = dest.read_text().splitlines()
    niceness = [int(line[5:]) for line in lines if line.startswith("NICE=")]
    assert not set(lines) & set(removed)
    assert "SHRINKRAY_KEPT" in lines
    assert niceness == [min(os.nice(0) + 10, 19)]


def make_tool(folder, name):
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def test_system_tool_wins_over_bundled(tmp_path, monkeypatch):
    system = make_tool(tmp_path / "system", "zstd")
    make_tool(tmp_path / "bundled", "zstd")
    monkeypatch.setenv("PATH", str(tmp_path / "system"))

    assert find_tool("zstd", tmp_path / "bundled") == system


def test_bundled_tool_is_the_fallback(tmp_path, monkeypatch):
    bundled = make_tool(tmp_path / "bundled", "zstd")
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))

    assert find_tool("zstd", tmp_path / "bundled") == bundled


@pytest.mark.parametrize("bin_dir", [None, Path("/nonexistent")])
def test_missing_tool(bin_dir, tmp_path):
    with pytest.raises(ToolMissing):
        find_tool("shrinkray-no-such-tool", bin_dir)

    method = Method("x", "X", "shrinkray-no-such-tool", 1, "x")
    with pytest.raises(ToolMissing):
        compress(method, [b"abc"], tmp_path / "c", bin_dir)
    with pytest.raises(ToolMissing):
        list(decompress(method, tmp_path / "c", bin_dir))


READ_DURING_CTRL_C = """
import os, signal, sys, time
from pathlib import Path
from shrinkray_engine.methods import METHODS, decompress

signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
blocks = decompress(METHODS[sys.argv[1]], Path(sys.argv[2]), None)
size = len(next(blocks))
os.killpg(os.getpgrp(), signal.SIGINT)
time.sleep(0.2)
print(size + sum(len(block) for block in blocks))
"""


@pytest.mark.parametrize("method_id", METHOD_IDS)
def test_ctrl_c_does_not_reach_the_tool(method_id, tmp_path):
    """A terminal sends it to every program in its group, and xz unblocks it.

    The tool can't be done yet when it comes: nobody has read its output.
    """
    path = tmp_path / "chunk"
    compress(METHODS[method_id], pieces_of(DATA), path, None)
    result = subprocess.run(
        [sys.executable, "-c", READ_DURING_CTRL_C, method_id, str(path)],
        env={**os.environ, "PYTHONPATH": str(Path(methods.__file__).parent.parent)},
        start_new_session=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.stdout == f"{len(DATA)}\n", result.stderr

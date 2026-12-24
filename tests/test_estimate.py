"""Estimates: what they say, and that they leave the game and the drive alone."""

import errno
import os
import random
import shutil
import signal
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
from test_pack import KB, MB, OLD, Usage, never, on_disk, quiet, run
from test_recover import state
from test_unpack import attributes

from shrinkray_engine import estimate as estimate_module
from shrinkray_engine import methods
from shrinkray_engine import store as store_module
from shrinkray_engine.estimate import Estimate, estimate, worth_it
from shrinkray_engine.methods import METHODS
from shrinkray_engine.model import (
    BadInput,
    Busy,
    ChangeReason,
    DriveError,
    InstallFolderMissing,
    LibraryMissing,
    SourceChanged,
    ToolMissing,
)
from shrinkray_engine.pack import plan
from shrinkray_engine.recover import State, clean_trash
from shrinkray_engine.store import Store, store_dir

SIZE = 2 * MB
REAL_SCALE = {
    name: getattr(estimate_module, name) for name in ("SAMPLE_BLOCK", "WRITE_TEST")
}


@pytest.fixture(autouse=True)
def small_scale(monkeypatch):
    monkeypatch.setattr(estimate_module, "SAMPLE_BLOCK", 64 * KB)
    monkeypatch.setattr(estimate_module, "WRITE_TEST", MB)


def noise(seed, size):
    return random.Random(seed).randbytes(size)


def ask(game, files, progress=quiet, should_stop=never, sample=MB, slow=512 * KB):
    return estimate(game, files, None, progress, should_stop, sample, slow)


def shares(estimates, size):
    return [estimate.saved_bytes / size for estimate in estimates]


def stores(game):
    """Everything in the folder that holds the stores."""
    folder = store_dir(game).parent
    return sorted(str(path.relative_to(folder)) for path in folder.rglob("*"))


@pytest.fixture
def mixed(fake_game):
    """Half noise, half zeros."""
    data = {"a.pak": noise(1, SIZE), "data/b.pak": b"\0" * SIZE}
    return fake_game({path: (body, OLD) for path, body in data.items()})


# Savings


def test_random_data_is_not_worth_it(fake_game, entries):
    game = fake_game({"a.pak": (noise(1, SIZE), OLD)})
    estimates = ask(game, entries(game))
    assert [each.method for each in estimates] == list(METHODS)
    assert all(0 <= share < 0.05 for share in shares(estimates, SIZE))
    assert not worth_it(estimates, game.size)


def test_repetitive_data_is_worth_it(fake_game, entries):
    game = fake_game({"a.pak": (b"the same words again. " * 100_000, OLD)})
    estimates = ask(game, entries(game))
    assert all(share > 0.5 for share in shares(estimates, game.size))
    assert worth_it(estimates, game.size)
    for each in estimates:
        numbers = (each.saved_bytes, each.compress_seconds, each.restore_seconds)
        assert all(type(number) is int and number > 0 for number in numbers)


def test_protected_files_count_as_unsaved(fake_game, entries):
    game = fake_game(
        {"a.pak": (b"\0" * SIZE, OLD), "protected.pak": (b"\0" * 50 * SIZE, OLD)}
    )
    estimates = ask(game, entries(game, "a.pak"))
    assert all(0.9 * SIZE < each.saved_bytes <= SIZE for each in estimates)
    assert not worth_it(estimates, game.size)


@pytest.mark.parametrize("size", [1, 100, 65 * KB, 700 * KB])
def test_game_smaller_than_the_sample(fake_game, entries, size):
    game = fake_game({"a.pak": (b"\0" * size, OLD)})
    estimates = ask(game, entries(game))
    assert len(estimates) == len(METHODS)
    assert all(0 <= each.saved_bytes <= size for each in estimates)
    assert all(each.compress_seconds >= 1 for each in estimates)


def test_no_files(mixed):
    assert ask(mixed, []) == [Estimate(method, 0, 0, 0) for method in METHODS]
    assert not worth_it(ask(mixed, []), mixed.size)


@pytest.mark.parametrize("huge_first", [True, False])
@pytest.mark.parametrize("huge_compresses", [True, False])
def test_one_huge_file_hides_nothing(fake_game, entries, huge_first, huge_compresses):
    """A quarter of the game is in small files of the other kind."""
    huge, small = 6 * MB, 128 * KB
    zeros = b"\0" * huge
    files = {
        f"{'z' if huge_first else 'a'}/{number}.pak": (
            noise(number, small) if huge_compresses else zeros[:small],
            OLD,
        )
        for number in range(16)
    }
    files["m.pak"] = (zeros if huge_compresses else noise(99, huge), OLD)
    game = fake_game(files)
    expected = 0.75 if huge_compresses else 0.25
    for share in shares(ask(game, entries(game)), game.size):
        assert abs(share - expected) < 0.05


def test_slow_methods_profit_from_the_larger_sample(fake_game, entries):
    """One block is too few to see both kinds of data."""
    zeros, other = b"\0" * MB, noise(1, MB)
    game = fake_game({"a.pak": (zeros + other, OLD), "b.pak": (other + zeros, OLD)})
    estimates = ask(game, entries(game), slow=128 * KB)
    for share in shares(estimates, game.size):
        assert abs(share - 0.5) < 0.1


def test_the_small_sample_is_like_the_large_one():
    """Taken evenly from the row, all of these would be noise."""
    blocks = [noise(n, 64 * KB) if n % 4 else b"\0" * 64 * KB for n in range(64)]
    chosen = estimate_module._most_alike(blocks, 512 * KB)
    assert len(chosen) == 8
    assert sum(not any(block) for block in chosen) == 2
    assert estimate_module._most_alike(blocks, 100 * MB) == blocks
    assert len(estimate_module._most_alike(blocks, 1)) == 1


def test_real_scale(fake_game, entries, monkeypatch):
    """The default samples, and the options the tools really get."""
    for name, value in REAL_SCALE.items():
        monkeypatch.setattr(estimate_module, name, value)
    commands = []
    real = methods._command

    def noting(*args):
        commands.append(real(*args))
        return commands[-1]

    monkeypatch.setattr(methods, "_command", noting)
    game = fake_game({"a.pak": (noise(1, 5 * MB) + b"\0" * 5 * MB, OLD)})
    estimates = estimate(game, entries(game), None, quiet, never)
    assert [each.method for each in estimates] == list(METHODS)
    assert all(abs(share - 0.5) < 0.05 for share in shares(estimates, game.size))
    assert any({"-19", "-B4194304", "--zstd=ovlog=1"} <= set(c) for c in commands)
    assert any({"-6", "--block-size=4194304"} <= set(c) for c in commands)


def test_the_order_of_the_methods_does_not_matter(mixed, entries, monkeypatch):
    listed = entries(mixed)
    usual = {each.method: each.saved_bytes for each in ask(mixed, listed)}
    backwards = dict(reversed(METHODS.items()))
    monkeypatch.setattr(estimate_module, "METHODS", backwards)
    estimates = ask(mixed, listed)
    assert [each.method for each in estimates] == list(backwards)
    assert {each.method: each.saved_bytes for each in estimates} == usual


def test_the_same_files_give_the_same_sample(mixed, entries):
    first, second = (ask(mixed, entries(mixed)) for _ in range(2))
    assert [e.saved_bytes for e in first] == [e.saved_bytes for e in second]


@pytest.mark.parametrize("sample", [64 * KB, 300 * KB, MB, 10 * MB])
def test_sample_is_spread_and_within_its_size(mixed, entries, sample):
    listed = [vars(file) for file in entries(mixed)]
    blocks = estimate_module._choose_sample(listed, sample)
    taken = []
    for pieces in blocks:
        for piece in pieces:
            start = piece.file_offset
            assert 0 <= start < start + piece.length <= piece.file["size"]
            base = 0 if piece.file["path"] == "a.pak" else SIZE
            taken.append((base + start, base + start + piece.length))
    assert taken == sorted(taken)
    assert all(end <= start for (_, end), (start, _) in zip(taken, taken[1:]))
    size = sum(end - start for start, end in taken)
    assert size == min(2 * SIZE, sample // (64 * KB) * 64 * KB)
    if len(blocks) > 1:
        gaps = [start - end for (_, end), (start, _) in zip(taken, taken[1:])]
        assert max(gaps) <= 2 * 2 * SIZE / len(blocks)


@pytest.mark.parametrize(
    ("saved", "total", "expected"),
    [(50, 1000, True), (49, 1000, False), (0, 0, False), (0, 1000, False)],
)
def test_worth_it_is_about_the_best_method(saved, total, expected):
    estimates = [Estimate("fast", 0, 1, 1), Estimate("maximum", saved, 1, 1)]
    assert worth_it(estimates, total) is expected
    assert worth_it([], total) is False


# Time

Speed = estimate_module._Speed
Drive = estimate_module._Drive


def seconds(chunks, ratio=0.5, read=1, write=2, compress=3, decompress=1, block=0):
    return estimate_module._job_seconds(
        chunks,
        0,
        ratio,
        Drive(read, write, flush=0),
        Speed(0, compress, block),
        Speed(0, decompress),
    )


def test_steps_at_once_take_as_long_as_the_slowest_and_others_add_up():
    # For 10 bytes: read 10, compress 30, write 10; then read 5, decompress 10.
    assert seconds([10], block=100) == (30 + 10 + 10, 10 + 20)
    assert seconds([10], block=100, read=9) == (90 + 10 + 45, 45 + 20)
    assert seconds([10, 20], block=100) == (150, 90)


def test_a_fast_tool_waits_while_the_job_reads():
    assert seconds([10]) == (10 + 30 + 10 + 10, 10 + 20)


def test_starting_a_tool_counts_for_each_chunk():
    speed = Speed(start=1, byte=0)
    drive = Drive(0, 0, 0)
    assert estimate_module._job_seconds([1] * 5, 5, 1, drive, speed, speed) == (10, 5)


@pytest.mark.parametrize(("sha1", "read"), [(3, 1), (1, 3)])
def test_compressing_begins_with_the_check(mixed, entries, monkeypatch, sha1, read):
    """It reads the whole game once more, and hashes meanwhile."""
    drive = Drive(read, 0, 0)
    monkeypatch.setattr(estimate_module, "_sha1_seconds", lambda sample: sha1)
    monkeypatch.setattr(
        estimate_module._Estimator, "_measure_drive", lambda *args: drive
    )
    fast = ask(mixed, entries(mixed))[0]
    ratio = 1 - fast.saved_bytes / mixed.size
    job = mixed.size * read * (1 + ratio)  # reading the files, then the chunks
    assert fast.compress_seconds == pytest.approx(3 * mixed.size + job, abs=60)
    assert fast.restore_seconds == pytest.approx(mixed.size * read * ratio, abs=60)


def test_every_restored_file_is_flushed_with_its_folder():
    speed = Speed(0, 0)
    drive = Drive(0, 0, flush=1)
    _, few = estimate_module._job_seconds([100], 1, 1, drive, speed, speed)
    _, many = estimate_module._job_seconds([100], 11, 1, drive, speed, speed)
    assert many - few == 20


@pytest.mark.parametrize(
    ("size", "workers", "longest"),
    [
        (320, 4, 96),  # ten blocks, so the last two make a third round
        (128, 4, 32),
        (129, 4, 33),
        (160, 4, 64),
        (20, 4, 20),
        (512, 1, 512),
    ],
)
def test_threads_wait_for_the_last_block(size, workers, longest):
    assert Speed(0, 1, block=32, workers=workers).seconds(size) == longest


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_a_pause_is_not_measured(mixed, entries, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(estimate_module, "perf_counter", clock)
    pauses = [100, 0]

    def progress(done, total):
        clock.now += pauses.pop(0)

    job = estimate_module._Estimator(mixed, entries(mixed), None, progress, never)
    runs = []

    def work():
        runs.append(clock.now)
        clock.now += 1 if len(runs) == 1 else 7  # a tool works on while paused
        job.advance(KB)
        return "result"

    assert job.timed(work) == ("result", 7)
    assert len(runs) == 2
    assert job.done == KB


def test_a_caller_that_always_blocks_ends_too(mixed, entries, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(estimate_module, "perf_counter", clock)

    def progress(done, total):
        clock.now += 100

    job = estimate_module._Estimator(mixed, entries(mixed), None, progress, never)
    assert job.timed(lambda: job.advance(1)) == (None, 0)


def test_processor_time_of_a_repeated_measurement_counts_once(
    mixed, entries, monkeypatch
):
    clock, processor = Clock(), Clock()
    monkeypatch.setattr(estimate_module, "perf_counter", clock)
    monkeypatch.setattr(estimate_module, "_tools_processor_time", processor)
    monkeypatch.setattr(estimate_module, "_workers", lambda tool: 4)
    pauses = [100, 0]
    job = estimate_module._Estimator(
        mixed, entries(mixed), None, lambda *told: None, never
    )

    def compress(method, sample, out, options=()):
        clock.now += 10
        processor.now += 8
        job._call(lambda: setattr(clock, "now", clock.now + pauses.pop(0)))
        return 1

    monkeypatch.setattr(job, "_compress", compress)
    monkeypatch.setattr(job, "_decompress", lambda method, source: None)
    monkeypatch.setattr(job, "_start_times", lambda method: (0, 0))
    _, speed, _ = job._try_slow(METHODS["maximum"], [b"\0" * 100])
    assert not pauses
    slower = estimate_module.SLOW_TOOLS["maximum"].slower
    assert speed.byte == pytest.approx(8 / 100 * slower)


# The drive


def test_reading_asks_for_the_drive_and_not_the_cache(mixed, entries, monkeypatch):
    asked = []
    if hasattr(os, "posix_fadvise"):
        real = os.posix_fadvise
        monkeypatch.setattr(
            os, "posix_fadvise", lambda *args: (asked.append(args), real(*args))
        )
    else:
        fcntl = estimate_module.fcntl
        real = fcntl.fcntl
        monkeypatch.setattr(
            fcntl, "fcntl", lambda *args: (asked.append(args), real(*args))[1]
        )
    ask(mixed, entries(mixed))
    assert len(asked) >= MB // (64 * KB)


def test_a_drive_that_cannot_skip_the_cache(mixed, entries, monkeypatch):
    def refuse(*args):
        raise OSError(errno.EINVAL, "not supported")

    if hasattr(os, "posix_fadvise"):
        monkeypatch.setattr(os, "posix_fadvise", refuse)
    else:
        monkeypatch.setattr(estimate_module.fcntl, "fcntl", refuse)
    assert len(ask(mixed, entries(mixed))) == len(METHODS)


def test_a_platform_that_cannot_skip_the_cache(mixed, entries, monkeypatch):
    monkeypatch.delattr(os, "posix_fadvise", raising=False)
    monkeypatch.delattr(estimate_module.fcntl, "F_NOCACHE", raising=False)
    monkeypatch.delattr(os, "memfd_create", raising=False)
    assert len(ask(mixed, entries(mixed))) == len(METHODS)


def test_no_write_test_on_a_nearly_full_drive(mixed, entries, monkeypatch):
    def never_written(store):
        raise AssertionError("the drive is nearly full")

    monkeypatch.setattr(shutil, "disk_usage", lambda path: Usage(100 * MB, 0, 2 * MB))
    monkeypatch.setattr(Store, "nameless_file", never_written)
    estimates = ask(mixed, entries(mixed))
    assert all(share > 0.45 for share in shares(estimates, mixed.size))
    assert all(each.restore_seconds >= 1 for each in estimates)


@pytest.mark.parametrize("number", [errno.ENOSPC, errno.EDQUOT, errno.EIO])
def test_drive_that_fills_up_during_the_write_test(mixed, entries, monkeypatch, number):
    @contextmanager
    def full(store):
        raise OSError(number, "no")
        yield

    monkeypatch.setattr(Store, "nameless_file", full)
    assert len(ask(mixed, entries(mixed))) == len(METHODS)


@pytest.mark.parametrize("call", ["mkdir", "open"])
def test_drive_without_room_for_the_lock(mixed, entries, monkeypatch, call):
    real = getattr(os, call)

    def full(path, *args, **kwargs):
        if ".shrinkray" in str(path):
            raise OSError(errno.ENOSPC, "full", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "disk_usage", lambda path: Usage(100 * MB, 0, 0))
    monkeypatch.setattr(os, call, full)
    assert len(ask(mixed, entries(mixed))) == len(METHODS)


def test_a_guess_is_slower_than_the_drive_reads():
    fast, slow = (estimate_module._guess_drive(read) for read in (1e-10, 1e-7))
    assert fast.write > 1e-10 and slow.write > 1e-7
    assert fast.flush > 0


# What it leaves alone


def test_estimate_changes_nothing(mixed, entries):
    before = attributes(mixed)
    data = on_disk(mixed)
    ask(mixed, entries(mixed))
    assert attributes(mixed) == before
    assert on_disk(mixed) == data
    assert stores(mixed) == [f"{mixed.appid}.lock"]
    assert state(mixed) is State.NONE
    assert run(mixed, entries(mixed), chunk_size=MB).completed


def test_stopping_at_any_moment(mixed, entries):
    asked = 0

    def count():
        nonlocal asked
        asked += 1
        return False

    assert ask(mixed, entries(mixed), should_stop=count)
    assert asked > 10
    for allowed in range(asked):
        left = iter(range(allowed))
        stop = lambda: next(left, None) is None  # noqa: E731
        assert ask(mixed, entries(mixed), should_stop=stop) is None
        assert stores(mixed) == [f"{mixed.appid}.lock"]
    assert state(mixed) is State.NONE


def test_progress_goes_up_to_the_total(mixed, entries):
    told = []
    ask(mixed, entries(mixed), progress=lambda *numbers: told.append(numbers))
    done = [each for each, _ in told]
    assert done == sorted(done)
    assert len({total for _, total in told}) == 1
    assert told[-1][0] == told[-1][1] > 0


KILLED = """
import os, signal, sys
from pathlib import Path
from shrinkray_engine import estimate, store
from shrinkray_engine.model import FileEntry, Game

library, moment = Path(sys.argv[1]), sys.argv[2]
folder = library / "steamapps" / "common" / "Fake Game"
info = os.lstat(folder / "a.pak")
files = [FileEntry("a.pak", info.st_size, info.st_mode, info.st_mtime_ns)]
game = Game(480, "Fake Game", library, folder, 0, info.st_size)

def die(*args, **kwargs):
    os.kill(os.getpid(), signal.SIGKILL)

if moment == "file has a name":
    store.shutil.rmtree = die
elif moment == "writing":
    estimate._write_all = die
estimate.WRITE_TEST = 1 << 20
estimate.estimate(game, files, None, lambda *a: None, lambda: False, 1 << 20, 1 << 19)
"""


@pytest.mark.parametrize("cleaner", ["estimate", "pack", "startup"])
@pytest.mark.parametrize("moment", ["file has a name", "writing"])
def test_killed_estimate_is_in_nobodys_way(mixed, entries, moment, cleaner):
    env = {**os.environ, "PYTHONPATH": str(Path(methods.__file__).parents[1])}
    command = [sys.executable, "-c", KILLED, str(mixed.library), moment]
    assert subprocess.run(command, env=env).returncode == -signal.SIGKILL
    lock = f"{mixed.appid}.lock"
    assert (stores(mixed) == [lock]) is (moment == "writing")
    assert state(mixed) is State.NONE
    if cleaner == "estimate":
        ask(mixed, entries(mixed))
    elif cleaner == "pack":
        assert run(mixed, entries(mixed), chunk_size=MB).completed
        assert state(mixed) is State.PACKED
        assert not any("trash" in name for name in stores(mixed))
        return
    else:
        clean_trash(mixed.library)
    assert stores(mixed) == [lock]


def test_busy_both_ways(mixed, entries):
    with Store(store_dir(mixed)).lock():
        with pytest.raises(Busy):
            ask(mixed, entries(mixed))
    refused = []

    def progress(done, total):
        if not refused:
            with pytest.raises(Busy) as caught:
                run(mixed, entries(mixed))
            refused.append(caught.value)

    assert ask(mixed, entries(mixed), progress=progress)
    assert refused


# Errors


@pytest.mark.parametrize("moment", ["before", "during"])
@pytest.mark.parametrize("change", ["missing", "touched", "symlink"])
@pytest.mark.parametrize("path", ["a.pak", "data/b.pak"])
def test_file_that_vanishes_or_changes(
    mixed, entries, tmp_path, moment, change, path
):
    listed = entries(mixed)
    target = mixed.install_dir / path
    left = [True]

    def alter(done=0, total=0):
        if not left:
            return
        left.clear()
        if change == "touched":
            os.utime(target, (OLD + 1, OLD + 1))
            return
        target.rename(tmp_path / "elsewhere")
        if change == "symlink":
            target.symlink_to(tmp_path / "elsewhere")

    if moment == "before":
        alter()
    with pytest.raises(SourceChanged) as caught:
        ask(mixed, listed, progress=alter)
    missing = change == "missing"
    reason = ChangeReason.MISSING if missing else ChangeReason.UPDATED
    assert (caught.value.path, caught.value.reason) == (path, reason)
    assert stores(mixed) == [f"{mixed.appid}.lock"]


def test_library_or_folder_that_is_gone(mixed, entries):
    listed = entries(mixed)
    shutil.rmtree(mixed.install_dir)
    with pytest.raises(InstallFolderMissing):
        ask(mixed, listed)
    shutil.rmtree(mixed.library)
    with pytest.raises(LibraryMissing):
        ask(mixed, listed)


@pytest.mark.parametrize("room_for_lock", [True, False])
def test_card_that_is_taken_out(mixed, entries, monkeypatch, room_for_lock):
    real = os.open

    def full(path, *args, **kwargs):
        if str(path).endswith(".lock"):
            raise OSError(errno.ENOSPC, "full", str(path))
        return real(path, *args, **kwargs)

    if not room_for_lock:
        monkeypatch.setattr(os, "open", full)

    def progress(done, total):
        if mixed.library.exists():
            mixed.library.rename(mixed.library.with_name("taken out"))

    with pytest.raises(LibraryMissing):
        ask(mixed, entries(mixed), progress=progress)


def test_missing_tool(mixed, entries, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ToolMissing):
        ask(mixed, entries(mixed))


def test_file_that_cannot_be_read(mixed, entries, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("root may read everything")
    (mixed.install_dir / "a.pak").chmod(0)
    with pytest.raises(DriveError):
        ask(mixed, entries(mixed))


def test_bad_input(mixed, entries):
    listed = entries(mixed)
    with pytest.raises(BadInput):
        ask(mixed, listed + listed)
    for sizes in ({"sample": 0}, {"slow": 0}):
        with pytest.raises(BadInput):
            ask(mixed, listed, **sizes)

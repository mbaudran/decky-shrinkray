"""Following, pausing and stopping a job, while it is inside a chunk."""

import os
import signal
import threading
import time

import pytest
from test_pack import (
    FAST,
    KB,
    MB,
    OLD,
    WITHOUT_CHUNKS,
    content,
    never,
    on_disk,
    quiet,
    recoverable,
)
from test_recover import resume, state, undo
from test_unpack import (
    assert_restored,
    attributes,
    chunks_of,
    flip,
    parts_of,
    roomy_drive,  # noqa: F401
)

from shrinkray_engine import control, methods, recover
from shrinkray_engine import pack as pack_module
from shrinkray_engine.model import Busy
from shrinkray_engine.pack import PackResult, continue_pack, pack
from shrinkray_engine.recover import State
from shrinkray_engine.store import Store, store_dir
from shrinkray_engine.unpack import unpack

SIZE = 8 * MB


@pytest.fixture
def big(fake_game, entries):
    """One chunk with a small file and a big one."""
    data = {"a.pak": content(1, 100 * KB), "data/big.pak": content(2, SIZE)}
    game = fake_game({path: (body, OLD) for path, body in data.items()})
    listed = entries(game)

    def compress(progress=quiet, should_stop=never):
        return pack(game, listed, FAST, None, progress, should_stop, 16 * MB)

    return game, data, attributes(game), compress


class Watch:
    """Follows a job, and asks it to stop once something is the case."""

    def __init__(self, stop_when):
        self.stop_when = stop_when
        self.told = []
        self.told_since = 0

    def progress(self, done, total):
        self.told.append((done, total))
        if self.asked():
            self.told_since += 1

    def asked(self):
        return self.stop_when(self)

    def reached(self, done):
        return bool(self.told) and self.told[-1][0] >= done


def test_stop_while_a_chunk_is_written(big):
    game, data, before, compress = big
    watch = Watch(lambda watch: watch.reached(3 * MB))
    assert compress(watch.progress, watch.asked) == PackResult(False, 0, 0)
    assert watch.told[-1][0] < 5 * MB
    assert watch.told_since <= 2
    assert on_disk(game) == data
    assert sorted(os.listdir(store_dir(game))) == WITHOUT_CHUNKS
    assert state(game) is State.PACKING
    assert undo(game)
    assert_restored(game, data, before)


def test_stop_while_a_new_chunk_is_checked(big):
    game, data, _, compress = big
    watch = Watch(lambda watch: chunks_of(game) != [])
    assert compress(watch.progress, watch.asked) == PackResult(False, 0, 0)
    assert 1 <= watch.told_since <= 2
    assert on_disk(game) == data
    assert sorted(os.listdir(store_dir(game))) == WITHOUT_CHUNKS
    assert resume(game)
    assert recoverable(game) == data


@pytest.mark.parametrize("after", [MB, 3 * MB, 5 * MB, 7 * MB])
@pytest.mark.parametrize("damaged", [False, True])
def test_stop_while_an_old_chunk_is_checked_again(big, after, damaged):
    """Its files are there: first they are hashed, then it is decompressed."""
    game, data, before, compress = big
    assert compress().completed
    with Store(store_dir(game)).lock():
        chunk = Store(store_dir(game)).chunk_path("00000.lz4")
        packed = chunk.read_bytes()
    for path, body in data.items():
        (game.install_dir / path).write_bytes(body)
        os.utime(game.install_dir / path, ns=(1, before[path][1]))
    if damaged:
        flip(chunk)
    there = chunk.read_bytes()
    watch = Watch(lambda watch: watch.reached(after))
    result = continue_pack(game, None, watch.progress, watch.asked)
    assert result == PackResult(False, 0, 0)
    assert watch.told_since <= 2
    assert on_disk(game) == data
    assert chunk.read_bytes() == there
    assert resume(game)
    assert chunk.read_bytes() == packed
    assert recoverable(game) == data


@pytest.mark.parametrize("job", ["unpack", "undo"])
def test_stop_while_a_chunk_is_restored(big, job):
    game, data, before, compress = big
    assert compress().completed
    watch = Watch(lambda watch: watch.reached(3 * MB))
    run = {"unpack": unpack, "undo": recover.undo}[job]
    assert run(game, None, watch.progress, watch.asked) is False
    assert watch.told[-1][0] < 5 * MB
    assert watch.told_since <= 2
    assert parts_of(game) == []
    assert on_disk(game) == {"a.pak": data["a.pak"]}
    assert chunks_of(game) == ["00000.lz4"]
    assert state(game) is State.RESTORING
    assert resume(game)
    assert_restored(game, data, before)


@pytest.mark.parametrize("job", [unpack, recover.undo])
def test_stop_while_files_that_are_there_are_hashed(big, monkeypatch, job):
    """A compression that was killed before it deleted anything is undone."""
    game, data, before, compress = big
    with monkeypatch.context() as patch:
        patch.setattr(pack_module._Packer, "_delete_if_packed", never_deletes)
        with pytest.raises(ZeroDivisionError):
            compress()
    events = Store(store_dir(game)).events()
    watch = Watch(lambda watch: len(watch.told) >= 4)
    assert job(game, None, watch.progress, watch.asked) is False
    assert watch.told_since <= 2
    assert on_disk(game) == data
    assert Store(store_dir(game)).events() == events
    assert state(game) is State.PACKING
    assert undo(game)
    assert_restored(game, data, before)


def never_deletes(packer, file):
    raise ZeroDivisionError


def test_many_small_blocks_are_as_good_as_a_big_one(monkeypatch):
    asked = []
    stop = control.StopCheck(lambda: asked.append(1))
    for _ in range(40):
        stop.worked(MB // 4)
    assert len(asked) == 10
    stop.worked(MB // 2)
    stop.now()
    stop.worked(MB // 2)
    assert len(asked) == 11


# A tool that takes its time


class Enough(Exception):
    pass


@pytest.mark.parametrize("script", ["exec sleep 30", "cat >/dev/null; exec sleep 30"])
def test_waiting_for_a_slow_tool_can_be_ended(tmp_path, monkeypatch, script):
    """One that takes no more input, and one that is still at work on it."""
    tool = tmp_path / "slow"
    tool.write_text(f"#!/bin/sh\n{script}\n")
    tool.chmod(0o755)
    monkeypatch.setattr(methods, "find_tool", lambda name, bin_dir: tool)
    monkeypatch.setattr(methods, "WAIT", 0.02)
    waits = []

    def on_wait():
        waits.append(1)
        if len(waits) == 5:
            raise Enough

    start = time.monotonic()
    with pytest.raises(Enough):
        methods.compress(FAST, [b"x" * MB], tmp_path / "out", None, on_wait)
    assert time.monotonic() - start < 10


def test_job_can_be_followed_and_stopped_while_the_tool_works(big, monkeypatch):
    game, data, _, compress = big
    real = methods._command

    def slow(*args):
        return ["sh", "-c", "cat >/dev/null; exec sleep 30", *real(*args)]

    monkeypatch.setattr(methods, "_command", slow)
    monkeypatch.setattr(methods, "WAIT", 0.02)
    watch = Watch(lambda watch: len(watch.told) > 15)
    assert compress(watch.progress, watch.asked) == PackResult(False, 0, 0)
    assert watch.told_since == 1
    assert on_disk(game) == data


# Pausing


def jobs_of(game, compress):
    """Each job, with what must be done before it."""

    def bring_back(progress, should_stop):
        return unpack(game, None, progress, should_stop)

    def pack_again(progress, should_stop):
        return recover.undo(game, None, progress, should_stop)

    return {
        "pack": ([], compress),
        "unpack": ([compress], bring_back),
        "pack again": (
            [compress, lambda: unpack(game, None, quiet, stop_after_the_file(game))],
            pack_again,
        ),
    }


def stop_after_the_file(game):
    return lambda: (game.install_dir / "a.pak").exists()


JOBS = ["pack", "unpack", "pack again"]


@pytest.mark.parametrize("name", JOBS)
def test_progress_is_told_about_every_megabyte(big, name):
    """At every stage, because a pause has to wait for it."""
    game, _, _, compress = big
    before, job = jobs_of(game, compress)[name]
    for step in before:
        step()
    told = []
    worked = []
    real = control.StopCheck.worked

    def noting(stop, count):
        worked.append((count, len(told)))
        real(stop, count)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(control.StopCheck, "worked", noting)
        job(lambda *step: told.append(step), never)
    # Each block of work is told before the next one, whatever is done to it.
    assert all(count <= MB for count, _ in worked)
    assert [number for _, number in worked] == sorted({n for _, n in worked})
    stages = {"pack": 2, "unpack": 1, "pack again": 1}[name]
    assert sum(count for count, _ in worked) >= stages * SIZE
    assert told == sorted(told)


@pytest.mark.parametrize("name", JOBS)
def test_pausing_in_progress_holds_the_job_and_loses_nothing(big, name):
    game, data, before, compress = big
    earlier, job = jobs_of(game, compress)[name]
    for step in earlier:
        step()
    paused, go_on = threading.Event(), threading.Event()
    threads = set()
    told = []
    results = []

    def progress(done, total):
        threads.add(threading.get_ident())
        told.append(done)
        if len(told) == 4:
            paused.set()
            assert go_on.wait(60)

    worker = threading.Thread(target=lambda: results.append(job(progress, never)))
    worker.start()
    assert paused.wait(60)
    held = state(game)
    chunks, parts = chunks_of(game), parts_of(game)
    time.sleep(0.5)
    assert len(told) == 4
    assert (chunks_of(game), parts_of(game)) == (chunks, parts)
    assert state(game) is held
    for other in (resume, undo):
        with pytest.raises(Busy):
            other(game)
    go_on.set()
    worker.join(60)

    assert threads == {worker.ident}
    assert told == sorted(told)
    if name == "unpack":
        assert results == [True]
        assert_restored(game, data, before)
    else:
        assert results[0] is True or results[0].completed
        assert state(game) is State.PACKED
        assert recoverable(game) == data
    # Nothing was done twice, except to check it.
    assert told.count(0) <= 1


@pytest.mark.parametrize("last", [resume, undo])
@pytest.mark.parametrize("call", [1, 5, 10, 15])
@pytest.mark.parametrize("name", JOBS)
def test_sigkill_while_paused(big, name, call, last):
    game, data, before, compress = big
    earlier, job = jobs_of(game, compress)[name]
    for step in earlier:
        step()
    listen, tell = os.pipe()
    pid = os.fork()
    if pid == 0:
        calls = []

        def progress(done, total):
            calls.append(1)
            if len(calls) == call:
                os.write(tell, b"p")
                time.sleep(60)

        try:
            job(progress, never)
            os.write(tell, b"d")
            time.sleep(60)
        finally:
            os._exit(1)
    os.close(tell)
    try:
        assert os.read(listen, 1) in b"pd"
    finally:
        os.close(listen)
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)

    began = state(game)
    kept = {p: b for p, b in recoverable(game).items() if p in data}
    assert kept == data
    assert last(game) is True
    going_back = began is State.RESTORING if last is resume else (
        began in (State.PACKING, State.PACKED)
    )
    if going_back or began is State.NONE:
        assert_restored(game, data, before)
    else:
        assert state(game) is State.PACKED
        assert on_disk(game) == {}
        assert recoverable(game) == data

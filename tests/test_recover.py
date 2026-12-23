import errno
import os
import shutil
import signal
import stat
import sys
import traceback
from contextlib import suppress

import pytest
from test_pack import (
    KB,
    OLD,
    content,
    never,
    on_disk,
    quiet,
    recoverable,
    rewrite,
    run,
    small,  # noqa: F401
    stop_after,
)
from test_unpack import (
    FOREIGN,
    QUOTED,
    SPLIT,
    attributes,
    chunks_of,
    make_uncovered,
    packed,  # noqa: F401
    parts_of,
    quick_tools,  # noqa: F401
    restore,
    roomy_drive,  # noqa: F401
)

from shrinkray_engine import recover
from shrinkray_engine.model import (
    BadStore,
    Busy,
    Conflict,
    InstallFolderMissing,
    LibraryMissing,
    SourceChanged,
    UndoImpossible,
)
from shrinkray_engine.recover import State, inspect
from shrinkray_engine.store import Store, store_dir


def state(game):
    return inspect(store_dir(game))


def resume(game, should_stop=never, on_kept=None):
    return recover.resume(game, None, quiet, should_stop, on_kept)


def undo(game, should_stop=never, on_kept=None):
    return recover.undo(game, None, quiet, should_stop, on_kept)


def snapshot(folder):
    """Every name below a folder, with all that a change would alter."""
    found = {}
    for path in [folder, *folder.rglob("*")]:
        info = os.lstat(path)
        body = path.read_bytes() if stat.S_ISREG(info.st_mode) else None
        found[str(path)] = (
            info.st_ino,
            info.st_mode,
            info.st_mtime_ns,
            info.st_ctime_ns,
            body,
        )
    return found


def assert_packed(game, data):
    assert state(game) is State.PACKED
    assert on_disk(game) == {}
    assert recoverable(game) == data
    names = {"manifest.json", "journal.jsonl", *chunks_of(game)}
    assert set(os.listdir(store_dir(game))) == names


def assert_normal(game, data, before):
    assert state(game) is State.NONE
    assert on_disk(game) == data
    assert attributes(game) == before
    assert os.listdir(store_dir(game).parent) == ["480.lock"]


# What inspect says


def test_states_from_start_to_end(small, entries):  # noqa: F811
    game, data = small
    before = attributes(game)
    assert state(game) is State.NONE
    assert not run(game, entries(game), should_stop=stop_after(2)).completed
    assert state(game) is State.PACKING
    assert resume(game) is True
    assert_packed(game, data)
    assert restore(game, stop_after(2)) is False
    assert state(game) is State.RESTORING
    assert resume(game) is True
    assert_normal(game, data, before)


def test_manifest_without_a_journal_is_a_compression(small, entries):  # noqa: F811
    game, data = small
    before = attributes(game)
    run(game, entries(game), should_stop=stop_after(0))
    (store_dir(game) / "journal.jsonl").unlink()
    assert state(game) is State.PACKING
    assert undo(game) is True
    assert_normal(game, data, before)


def test_restore_that_only_has_its_store_left(packed, monkeypatch):  # noqa: F811
    game, data, before = packed
    with monkeypatch.context() as patch:
        patch.setattr(Store, "remove", lambda store: None)
        assert restore(game)
    assert state(game) is State.RESTORING
    assert resume(game) is True
    assert_normal(game, data, before)


def test_inspect_changes_nothing_and_needs_no_lock(packed):  # noqa: F811
    game, *_ = packed
    restore(game, stop_after(2))
    store = Store(store_dir(game))
    store.temporary().write_bytes(b"unfinished")
    with open(store.path / "journal.jsonl", "ab") as journal:
        journal.write(b'{"event": "resto')
    there = snapshot(game.library)
    with store.lock():
        assert state(game) is State.RESTORING
        for job in (resume, undo):
            with pytest.raises(Busy):
                job(game)
    assert snapshot(game.library) == there


def test_inspect_during_jobs(packed, monkeypatch):  # noqa: F811
    """At every step of the other worker, the state is one it passes through."""
    game, *_ = packed
    seen = []
    for name in ("replace", "rename", "link", "unlink", "rmdir", "fsync"):

        def wrapper(*args, _real=getattr(os, name), **kwargs):
            seen.append(state(game))
            result = _real(*args, **kwargs)
            seen.append(state(game))
            return result

        monkeypatch.setattr(os, name, wrapper)

    def in_order():
        return [s for n, s in enumerate(seen) if n == 0 or s is not seen[n - 1]]

    assert restore(game, stop_after(3)) is False
    assert in_order() == [State.PACKED, State.RESTORING]
    seen.clear()
    assert undo(game)
    assert in_order() == [State.RESTORING, State.PACKING, State.PACKED]
    seen.clear()
    assert restore(game)
    assert in_order() == [State.PACKED, State.RESTORING, State.NONE]


@pytest.mark.parametrize("reader", ["events", "read_manifest"])
def test_restore_that_ends_while_inspect_reads(  # noqa: F811
    packed, monkeypatch, reader
):
    game, *_ = packed
    real = getattr(Store, reader)

    def read(store):
        with monkeypatch.context() as patch:
            patch.setattr(Store, reader, real)
            found = real(store)
            if store.path.exists():
                restore(game)
        return found

    restore(game, stop_after(2))
    monkeypatch.setattr(Store, reader, read)
    assert state(game) in (State.RESTORING, State.NONE)
    assert state(game) is State.NONE


def test_line_that_is_replaced_while_inspect_reads(  # noqa: F811
    packed, monkeypatch
):
    """append cuts off a torn line, so a reader can catch half of two lines."""
    game, *_ = packed
    real = Store.events
    calls = []

    def events(store):
        calls.append(1)
        if len(calls) == 1:
            raise BadStore("the journal is damaged at line 9")
        return real(store)

    monkeypatch.setattr(Store, "events", events)
    assert state(game) is State.PACKED


def damage_journal(line):
    def damage(store):
        with open(store.path / "journal.jsonl", "ab") as journal:
            journal.write(line + b"\n")

    return damage


@pytest.mark.parametrize(
    "damage",
    [
        damage_journal(b'{"event": "ver'),
        damage_journal(b'{"event": "verified", "chunk": "../x"}'),
        damage_journal(b'{"event": "started"}'),
        damage_journal(b'{"event": "done", "job": "dance"}'),
        lambda store: (store.path / "manifest.json").write_bytes(b"{"),
        lambda store: (store.path / "manifest.json").unlink(),
    ],
    ids=["line", "verified", "started", "done", "manifest", "no manifest"],
)
def test_damaged_store_is_never_called_empty(packed, damage):  # noqa: F811
    game, *_ = packed
    damage(Store(store_dir(game)))
    there = snapshot(game.library)
    for look in (state, resume, undo):
        with pytest.raises(BadStore):
            look(game)
    assert snapshot(game.library) == there


# The library is gone


@pytest.mark.parametrize("stopped", [None, 2])
def test_missing_library_is_unavailable_and_left_alone(  # noqa: F811
    packed, stopped
):
    game, data, _ = packed
    if stopped is not None:
        restore(game, stop_after(stopped))
    before = state(game)
    away = game.library.with_name("card taken out")
    game.library.rename(away)
    there = snapshot(away)
    for mount_point in (False, True):
        if mount_point:
            game.library.mkdir()
        assert state(game) is State.UNAVAILABLE
        for job in (resume, undo):
            with pytest.raises(LibraryMissing):
                job(game)
        assert game.library.exists() is mount_point
    assert os.listdir(game.library) == []
    assert snapshot(away) == there
    game.library.rmdir()
    away.rename(game.library)
    assert state(game) is before
    assert recoverable(game) == data


@pytest.mark.parametrize("reader", ["events", "verified", "read_manifest"])
def test_card_taken_out_while_inspect_reads(  # noqa: F811
    packed, monkeypatch, reader
):
    game, *_ = packed
    real = getattr(Store, reader)

    def read(store):
        if game.library.exists():
            game.library.rename(game.library.with_name("card taken out"))
        return real(store)

    monkeypatch.setattr(Store, reader, read)
    assert state(game) is State.UNAVAILABLE


def test_card_that_stops_answering_is_unavailable(  # noqa: F811
    packed, monkeypatch
):
    game, *_ = packed

    def broken(store):
        if game.library.exists():
            game.library.rename(game.library.with_name("card taken out"))
        raise OSError(errno.EIO, "no answer")

    monkeypatch.setattr(Store, "events", broken)
    assert state(game) is State.UNAVAILABLE


# Nothing to do


def test_job_that_begins_just_before_the_cleaning(  # noqa: F811
    small, entries, monkeypatch
):
    game, data = small
    store_dir(game).parent.mkdir()

    def look(path):
        found = inspect(path)
        run(game, entries(game), should_stop=stop_after(2))
        return found

    with monkeypatch.context() as patch:
        patch.setattr(recover, "inspect", look)
        assert resume(game) is False
    assert resume(game) is True
    assert_packed(game, data)


@pytest.mark.parametrize("job", [resume, undo])
def test_leftovers_without_game_data_are_cleaned(small, job):  # noqa: F811
    game, data = small
    before = attributes(game)
    assert job(game) is True
    assert not store_dir(game).parent.exists()

    store = Store(store_dir(game))
    store.path.mkdir(parents=True)
    store.temporary().write_bytes(b"{")
    trash = store.path.with_name("480.trash-0123456789abcdef")
    trash.mkdir()
    (trash / "00000.lz4").write_bytes(b"x")
    other = store.path.with_name("4800.trash-0123456789abcdef")
    other.mkdir()
    there = snapshot(game.library)
    assert state(game) is State.NONE
    assert snapshot(game.library) == there

    assert job(game) is True
    assert sorted(os.listdir(store.path.parent)) == ["480.lock", other.name]
    other.rmdir()
    assert_normal(game, data, before)


def test_leftovers_are_not_cleaned_under_another_worker(small):  # noqa: F811
    game, _ = small
    store = Store(store_dir(game))
    store.path.mkdir(parents=True)
    unfinished = store.temporary()
    unfinished.write_bytes(b"{")
    with store.lock():
        for job in (resume, undo):
            with pytest.raises(Busy):
                job(game)
    assert unfinished.exists()


def test_resuming_a_finished_compression_does_nothing(packed):  # noqa: F811
    game, *_ = packed
    there = snapshot(game.library)
    assert resume(game) is True
    assert snapshot(game.library) == there


def test_undoing_a_finished_compression_restores(packed):  # noqa: F811
    game, data, before = packed
    assert undo(game) is True
    assert_normal(game, data, before)


# Undoing half-finished jobs


@pytest.mark.parametrize("chunks", range(5))
@pytest.mark.parametrize("finish", [resume, undo])
def test_undo_keeps_its_direction_when_stopped(  # noqa: F811
    packed, entries, chunks, finish
):
    game, data, before = packed
    assert restore(game, stop_after(2)) is False
    assert undo(game, stop_after(chunks)) is False
    assert state(game) is State.PACKING
    assert finish(game) is True
    if finish is resume:
        assert_packed(game, data)
    else:
        assert_normal(game, data, before)
        run(game, entries(game), should_stop=stop_after(3))
        assert undo(game, stop_after(1)) is False
        assert state(game) is State.RESTORING
        assert undo(game) is True
        assert_packed(game, data)


def test_undo_that_cannot_start_changes_no_direction(packed):  # noqa: F811
    game, data, before = packed
    recover.undo(game, None, quiet, stop_after(1))
    recover.undo(game, None, quiet, stop_after(3))
    assert state(game) is State.PACKING
    missing = next(path for path in data if path not in on_disk(game))
    rewrite(game.install_dir / missing, FOREIGN)
    there = on_disk(game)
    with pytest.raises(Conflict):
        undo(game)
    assert state(game) is State.PACKING
    assert on_disk(game) == there
    (game.install_dir / missing).unlink()
    assert resume(game)
    assert undo(game)
    assert_normal(game, data, before)


@pytest.mark.parametrize("start", ["folder gone", "touched file"])
def test_restore_killed_before_the_game_could_be_packed(  # noqa: F811
    packed, start
):
    """Steam changed these before the restore. Only finishing it helps."""
    game, data, before = packed
    if start == "folder gone":
        shutil.rmtree(game.install_dir)
        expected = InstallFolderMissing
    else:
        rewrite(game.install_dir / SPLIT, data[SPLIT], OLD + 99)
        expected = SourceChanged
    Store(store_dir(game)).append({"event": "started", "job": "unpack"})
    there = recoverable(game)
    with pytest.raises(expected):
        undo(game)
    assert state(game) is State.RESTORING
    assert recoverable(game) == there == data
    assert resume(game)
    assert_normal(game, data, before)


# Kept files


def test_restore_that_kept_a_file_cannot_be_undone(packed):  # noqa: F811
    game, data, _ = packed
    make_uncovered(game)
    kept = []
    assert restore(game, stop_after(2)) is False
    there = snapshot(game.library)
    with pytest.raises(UndoImpossible, match=SPLIT) as caught:
        undo(game)
    assert caught.value.paths == [SPLIT]
    assert snapshot(game.library) == there
    assert state(game) is State.RESTORING

    assert resume(game, on_kept=kept.append) is True
    assert kept == [SPLIT]
    assert on_disk(game) == {**data, SPLIT: FOREIGN}
    assert state(game) is State.NONE


def test_kept_file_whose_original_came_back_does_not_matter(packed):  # noqa: F811
    game, data, before = packed
    make_uncovered(game)
    assert restore(game, stop_after(2)) is False
    target = game.install_dir / SPLIT
    rewrite(target, data[SPLIT])
    os.utime(target, ns=(1, before[SPLIT][1]))
    assert undo(game) is True
    assert_packed(game, data)


def test_undoing_a_compression_tells_what_is_kept(small, entries):  # noqa: F811
    game, data = small
    run(game, entries(game), should_stop=stop_after(1))
    rewrite(game.install_dir / SPLIT, FOREIGN)
    kept = []
    assert undo(game, on_kept=kept.append) is True
    assert kept == [SPLIT]
    assert on_disk(game) == {**data, SPLIT: FOREIGN}


# A torn last line


@pytest.mark.parametrize("job", ["pack", "unpack"])
@pytest.mark.parametrize("finish", [resume, undo])
def test_torn_line_is_as_if_it_was_never_written(  # noqa: F811
    packed, job, finish
):
    game, data, before = packed
    restore(game, stop_after(3))
    if job == "pack":
        undo(game, stop_after(1))
    was = state(game)
    other = "unpack" if job == "pack" else "pack"
    with open(store_dir(game) / "journal.jsonl", "ab") as journal:
        journal.write(b'{"event": "started", "job": "%s"}' % other.encode())
    assert state(game) is was
    assert finish(game) is True
    if (finish is resume) == (job == "pack"):
        assert_packed(game, data)
    else:
        assert_normal(game, data, before)


# Real kills

# The last ones also fall inside an append, and between a file's last touches.
KILL_STEPS = (
    *("replace", "rename", "link", "unlink", "rmdir"),
    *("mkdir", "ftruncate", "fsync", "pwrite", "fchmod", "utime"),
)


def in_child(job, moment=None):
    """Run a job in a child process, which may kill itself with SIGKILL.

    It does so at the given moment, counted before and after every journal
    append and every step in KILL_STEPS. Returns whether it was killed.
    """
    pid = os.fork()
    if pid == 0:
        try:
            if moment is not None:
                die_at(moment)
            job()
            os._exit(0)
        except BaseException:
            traceback.print_exc(file=sys.__stderr__)
            sys.__stderr__.flush()
        finally:
            os._exit(1)
    status = os.waitpid(pid, 0)[1]
    if os.WIFSIGNALED(status):
        assert os.WTERMSIG(status) == signal.SIGKILL
        return True
    assert os.WEXITSTATUS(status) == 0, "the job failed, see its traceback"
    return False


def die_at(moment):
    left = moment

    def tick():
        nonlocal left
        if left == 0:
            os.kill(os.getpid(), signal.SIGKILL)
        left -= 1

    def dying(real):
        def wrapper(*args, **kwargs):
            tick()
            result = real(*args, **kwargs)
            tick()
            return result

        return wrapper

    for name in KILL_STEPS:
        setattr(os, name, dying(getattr(os, name)))
    Store.append = dying(Store.append)


@pytest.fixture
def tiny(fake_game):
    """Two files that share a chunk, and one that is split over two."""
    data = {
        "a.pak": content(1, KB),
        "data/b.pak": content(2, KB),
        "data/split.pak": content(3, 5 * KB),
    }
    game = fake_game({path: (body, OLD) for path, body in data.items()})
    for number, path in enumerate(sorted(data)):
        os.utime(game.install_dir / path, ns=(1, OLD * 10**9 + 123456789 + number))
        os.chmod(game.install_dir / path, (0o644, 0o755, 0o440)[number])
    return game, data, attributes(game)


def progress_made(game):
    """The game files and chunks there are, without unfinished ones."""
    files = set(on_disk(game)) - {
        str(part.relative_to(game.install_dir)) for part in parts_of(game)
    }
    return files, set(chunks_of(game)), store_dir(game).exists()


def assert_whole(game, data, moment):
    found = recoverable(game)
    assert {path: found.get(path) for path in data} == data, moment


def check_kills(game, data, before, job, start, directions, step=1):
    """Kill a job at each moment, then recover in every way.

    Each time once without trouble, and once killed again on the way, with the
    last word going to either resume or undo. Returns the number of moments.
    """
    steamapps = game.library / "steamapps"
    shutil.copytree(steamapps, start)

    def again():
        shutil.rmtree(steamapps)
        shutil.copytree(start, steamapps)

    def expect(began, first):
        """Where a recovery from this state has to end."""
        if began is State.NONE:
            return State.NONE
        towards_packed = began in (State.PACKING, State.PACKED)
        if began is State.PACKED and first is resume:
            return State.PACKED
        return State.PACKED if towards_packed is (first is resume) else State.NONE

    def assert_ended(end):
        if end is State.PACKED:
            assert_packed(game, data)
        else:
            assert state(game) is State.NONE
            assert on_disk(game) == data
            assert attributes(game) == before
            assert not store_dir(game).exists()

    for moment in range(0, sys.maxsize, step):
        for number, first in enumerate((resume, undo, resume, undo)):
            again()
            killed = in_child(job, moment)
            began = state(game)
            assert began in directions, moment
            assert_whole(game, data, moment)
            end = expect(began, first)

            if number >= 2:
                made = progress_made(game)
                in_child(lambda: first(game), moment * 7 % 101)
                assert_whole(game, data, moment)
                now = state(game)
                # Once it changed anything, its direction must be known.
                if progress_made(game) != made:
                    going = {State.PACKED: State.PACKING, State.NONE: State.RESTORING}
                    assert now in (end, going[end]), moment
                last = undo if (moment // step + number) % 2 else resume
                end = expect(now, last)
                assert last(game) is True
            else:
                assert first(game) is True
            assert_ended(end)
        if not killed:
            return moment


def pack_tiny(game, entries):
    # Listed here, not in the job: a killed job must not have to scan again.
    listed = entries(game)
    return lambda: run(game, listed, chunk_size=3 * KB)


def test_sigkill_while_compressing(quick_tools, tiny, entries, tmp_path):  # noqa: F811
    game, data, before = tiny
    job = pack_tiny(game, entries)
    allowed = {State.NONE, State.PACKING, State.PACKED}
    moments = check_kills(game, data, before, job, tmp_path / "start", allowed)
    assert moments > 80


def test_sigkill_while_restoring(quick_tools, tiny, entries, tmp_path):  # noqa: F811
    game, data, before = tiny
    pack_tiny(game, entries)()
    allowed = {State.PACKED, State.RESTORING, State.NONE}
    moments = check_kills(
        game, data, before, lambda: restore(game), tmp_path / "start", allowed
    )
    assert moments > 80


def test_sigkill_with_the_real_tools(tiny, entries, tmp_path):
    """The compressor may outlive its killed parent for a moment."""
    game, data, before = tiny
    job = pack_tiny(game, entries)
    allowed = {State.NONE, State.PACKING, State.PACKED}
    check_kills(game, data, before, job, tmp_path / "start", allowed, step=25)


def test_sigkill_while_a_compressor_runs(small, entries, monkeypatch):  # noqa: F811
    game, data = small
    before = attributes(game)
    listed = entries(game)

    def die(done, total):
        os.kill(os.getpid(), signal.SIGKILL)

    assert in_child(lambda: run(game, listed, progress=die))
    assert state(game) is State.PACKING
    assert undo(game) is True
    assert_normal(game, data, before)

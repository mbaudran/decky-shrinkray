import errno
import json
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
    Killed,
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
    AlreadyPacked,
    BadStore,
    Busy,
    Conflict,
    Damaged,
    FileEntry,
    InstallFolderMissing,
    LibraryMissing,
    SourceChanged,
    UndoImpossible,
    UnsafePath,
)
from shrinkray_engine.paths import part_path
from shrinkray_engine.recover import State, clean_trash, discard_archive, inspect
from shrinkray_engine.store import RESTORE_KIT, Store, store_dir
from shrinkray_engine.unpack import unpack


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
    assert set(os.listdir(store_dir(game))) - {RESTORE_KIT} == names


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


def finish_but_keep_the_store(game, monkeypatch):
    """As if a restore was killed just before it removed the store."""
    with monkeypatch.context() as patch:
        patch.setattr(Store, "remove", lambda store: None)
        assert restore(game)


@pytest.mark.parametrize("change", ["uninstalled", "updated"])
def test_store_of_a_finished_restore_goes_whatever_became_of_the_game(  # noqa: F811
    packed, monkeypatch, change
):
    game, data, _ = packed
    finish_but_keep_the_store(game, monkeypatch)
    if change == "uninstalled":
        shutil.rmtree(game.install_dir)
        there = {}
    else:
        (game.install_dir / SPLIT).unlink()
        rewrite(game.install_dir / SPLIT, FOREIGN)
        there = {**data, SPLIT: FOREIGN}
    kept = []
    assert resume(game, on_kept=kept.append) is True
    assert kept == []
    assert state(game) is State.NONE
    assert on_disk(game) == there
    assert not store_dir(game).exists()
    assert game.install_dir.exists() is (change == "updated")


def test_kept_files_are_told_even_if_only_the_store_is_left(  # noqa: F811
    packed, monkeypatch
):
    """The run that kept them may have been killed before anyone was told."""
    game, data, _ = packed
    make_uncovered(game)
    assert restore(game, stop_after(1)) is False
    finish_but_keep_the_store(game, monkeypatch)
    kept = []

    def tell(path):
        assert store_dir(game).exists()
        kept.append(path)

    assert resume(game, on_kept=tell) is True
    assert kept == [SPLIT]  # once, though two runs kept it
    assert on_disk(game) == {**data, SPLIT: FOREIGN}
    assert not store_dir(game).exists()


def test_files_kept_before_the_latest_compression_are_not_told(  # noqa: F811
    packed, monkeypatch
):
    game, data, _ = packed
    make_uncovered(game)
    assert restore(game, stop_after(1)) is False
    rewrite(game.install_dir / SPLIT, data[SPLIT], OLD + 99)  # Steam's verify
    assert resume(game, stop_after(3)) is False
    assert undo(game) is True
    finish_but_keep_the_store(game, monkeypatch)
    kept = []
    assert resume(game, on_kept=kept.append) is True
    assert kept == []


@pytest.mark.parametrize("chunks", [0, 2])
def test_store_that_is_used_again_is_not_removed(  # noqa: F811
    packed, monkeypatch, chunks
):
    game, data, _ = packed
    finish_but_keep_the_store(game, monkeypatch)
    assert undo(game, stop_after(chunks)) is False
    assert state(game) is State.PACKING
    assert resume(game) is True
    assert_packed(game, data)
    assert restore(game, stop_after(0)) is False
    assert resume(game, stop_after(1)) is False
    assert recoverable(game) == data
    assert store_dir(game).exists()


def test_store_with_trusted_chunks_is_never_just_removed(  # noqa: F811
    packed
):
    """No kill leaves this. But the chunks may be the only copy."""
    game, data, before = packed
    Store(store_dir(game)).append({"event": "done", "job": "unpack"})
    assert resume(game) is True
    assert_normal(game, data, before)


def test_store_of_an_unfinished_restore_is_never_just_removed(packed):  # noqa: F811
    """Not even if no chunk is trusted: they may still hold missing files."""
    game, *_ = packed
    store = Store(store_dir(game))
    for chunk in chunks_of(game):
        store.append({"event": "dropped", "chunk": chunk})
    store.append({"event": "started", "job": "unpack"})
    with pytest.raises(Damaged):
        resume(game)
    assert len(chunks_of(game)) == 5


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


def test_inspect_waits_a_moment_before_it_looks_again(  # noqa: F811
    packed, monkeypatch
):
    game, *_ = packed
    waits = []
    monkeypatch.setattr(recover, "LOOK_DELAY", 0.05)
    monkeypatch.setattr(recover.time, "sleep", waits.append)
    assert state(game) is State.PACKED
    assert waits == []
    damage_journal(b"{")(Store(store_dir(game)))
    with pytest.raises(BadStore):
        state(game)
    assert waits == [0.05, 0.05]


@pytest.mark.parametrize("finish", [resume, undo])
@pytest.mark.parametrize("job", ["pack", "unpack"])
def test_journal_with_the_events_of_before_is_readable(  # noqa: F811
    packed, monkeypatch, job, finish
):
    """Older versions also noted each file that they deleted or restored."""
    game, data, before = packed
    store = Store(store_dir(game))
    lines = []
    for event in store.events():
        lines.append(event)
        if event["event"] == "verified":
            lines.append({"event": "deleted", "path": SPLIT})
    text = "".join(json.dumps(line) + "\n" for line in lines)
    (store.path / "journal.jsonl").write_text(text)
    assert state(game) is State.PACKED
    assert restore(game, stop_after(2)) is False
    for path in ("a.pak", "data/b.pak"):
        store.append({"event": "restored", "path": path})
    assert state(game) is State.RESTORING
    if job == "pack":
        assert undo(game, stop_after(1)) is False
        store.append({"event": "deleted", "path": QUOTED})
        assert state(game) is State.PACKING
    assert finish(game) is True
    if (finish is resume) == (job == "pack"):
        assert_packed(game, data)
    else:
        assert_normal(game, data, before)


def lose_chunks_and_start(store):
    for chunk in store.path.glob("*.lz4"):
        chunk.unlink()
    journal = store.path / "journal.jsonl"
    journal.write_bytes(b'{"event": "deleted", "path": "a.pak"}\n')


def damage_journal(line):
    def damage(store):
        with open(store.path / "journal.jsonl", "ab") as journal:
            journal.write(line + b"\n")

    return damage


def set_in_manifest(change):
    def damage(store):
        manifest = store.read_manifest()
        change(manifest)
        (store.path / "manifest.json").write_text(json.dumps(manifest))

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
        set_in_manifest(lambda manifest: manifest.update(install_dir="../x")),
        set_in_manifest(lambda manifest: manifest["files"][0].update(path="../x")),
        lambda store: (store.path / "journal.jsonl").unlink(),
        lambda store: (store.path / "journal.jsonl").write_bytes(
            b'{"event": "verified", "chunk": "00000.lz4", '
            b'"piece_hashes": [], "compressed_size": 1}\n'
        ),
        lose_chunks_and_start,
    ],
    ids=[
        *("line", "verified", "started", "done", "manifest", "no manifest"),
        *("install folder", "file path", "no journal", "no start"),
        "no chunks and no start",
    ],
)
def test_damaged_store_is_never_called_empty(packed, damage):  # noqa: F811
    game, *_ = packed
    damage(Store(store_dir(game)))
    there = snapshot(game.library)
    for look in (state, resume, undo):
        with pytest.raises(BadStore):
            look(game)
    assert snapshot(game.library) == there


def test_unsafe_manifest_without_its_library_is_unavailable(  # noqa: F811
    packed, monkeypatch
):
    game, *_ = packed

    def unsafe(store):
        if game.library.exists():
            game.library.rename(game.library.with_name("card taken out"))
        raise UnsafePath("../x")

    monkeypatch.setattr(Store, "read_manifest", unsafe)
    assert state(game) is State.UNAVAILABLE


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


@pytest.mark.parametrize("job", [resume, undo])
@pytest.mark.parametrize("start", ["none", "half packed", "packed", "half restored"])
def test_nobody_can_change_the_state_once_it_is_read(  # noqa: F811
    small, entries, monkeypatch, job, start
):
    """Or the job would run in a direction that is no longer right."""
    game, _ = small
    store = Store(store_dir(game))
    if start == "none":
        store.path.parent.mkdir()
    else:
        chunks = stop_after(2) if start == "half packed" else never
        run(game, entries(game), should_stop=chunks)
    if start == "half restored":
        restore(game, stop_after(2))
    looks = []

    def look(path):
        looks.append(1)
        with pytest.raises(Busy):
            with store.lock():
                pass
        return inspect(path)

    monkeypatch.setattr(recover, "inspect", look)
    assert job(game) is True
    assert looks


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


@pytest.mark.parametrize("finished", [True, False])
def test_file_kept_before_a_later_compression_does_not_matter(  # noqa: F811
    packed, monkeypatch, finished
):
    """Neither when that one was finished, nor when it was killed at the end."""
    game, data, _ = packed
    make_uncovered(game)
    assert restore(game, stop_after(1)) is False
    rewrite(game.install_dir / SPLIT, data[SPLIT], OLD + 99)  # Steam's verify
    assert resume(game, stop_after(3)) is False
    real = Store.append

    def append(store, event):
        if event["event"] == "done" and not finished:
            raise Killed
        real(store, event)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "append", append)
        with suppress(Killed):
            undo(game)
    assert on_disk(game) == {}
    assert state(game) is (State.PACKED if finished else State.PACKING)
    assert undo(game, stop_after(0)) is False
    assert state(game) is State.RESTORING
    assert undo(game) is True
    assert_packed(game, data)

    # This restore does not keep the file, so it must not be said to.
    assert restore(game, stop_after(0)) is False
    rewrite(game.install_dir / SPLIT, data[SPLIT], OLD + 5)
    with pytest.raises(SourceChanged):
        undo(game)


def test_undo_is_refused_truthfully_when_only_the_date_differs(  # noqa: F811
    packed
):
    game, data, before = packed
    make_uncovered(game)
    assert restore(game, stop_after(1)) is False
    rewrite(game.install_dir / SPLIT, data[SPLIT], OLD + 99)
    with pytest.raises(UndoImpossible, match="content or date") as caught:
        undo(game)
    assert "finish" in str(caught.value)
    assert resume(game) is True
    assert_normal(game, data, before)


def test_kept_file_that_was_removed_is_called_missing(packed):  # noqa: F811
    """Finishing the restore would not work, so it must not be promised."""
    game, *_ = packed
    make_uncovered(game)
    assert restore(game, stop_after(1)) is False
    (game.install_dir / SPLIT).unlink()
    with pytest.raises(Damaged):
        undo(game)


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


# The restore kit


def write_kit(store):
    """Stands for the kit that is still to be built."""
    kit = store.path / RESTORE_KIT
    (kit / "engine").mkdir(parents=True, exist_ok=True)
    (kit / "restore.sh").write_text("#!/bin/sh\n")
    (kit / "engine" / "store.py").write_text("pass\n")


@pytest.fixture
def with_kit(monkeypatch):
    """Have every compression write the kit once it has started."""
    real = Store.append

    def append(store, event):
        real(store, event)
        if event == {"event": "started", "job": "pack"}:
            write_kit(store)

    monkeypatch.setattr(Store, "append", append)


def test_kit_goes_with_the_store(small, entries, with_kit):  # noqa: F811
    game, data = small
    before = attributes(game)
    assert not run(game, entries(game), should_stop=stop_after(2)).completed
    assert state(game) is State.PACKING
    assert resume(game)
    assert_packed(game, data)
    assert (store_dir(game) / RESTORE_KIT / "restore.sh").exists()
    with pytest.raises(AlreadyPacked):
        run(game, entries(game) or [FileEntry("x", 1, 0o644, 1)])
    assert undo(game)
    assert_normal(game, data, before)


@pytest.mark.parametrize("job", [resume, undo])
@pytest.mark.parametrize("journal", ["none", "torn", "started"])
def test_kit_is_accepted_beside_an_early_journal(  # noqa: F811
    small, entries, job, journal
):
    game, data = small
    before = attributes(game)
    run(game, entries(game), should_stop=stop_after(0))
    store = Store(store_dir(game))
    if journal == "none":
        (store.path / "journal.jsonl").unlink()
    elif journal == "torn":
        (store.path / "journal.jsonl").write_bytes(b'{"event": "sta')
    write_kit(store)
    assert state(game) is State.PACKING
    assert job(game) is True
    if job is resume:
        assert_packed(game, data)
    else:
        assert_normal(game, data, before)


@pytest.mark.parametrize("job", ["pack", "resume", "undo"])
def test_kit_alone_is_no_store(small, entries, job):  # noqa: F811
    """It holds nothing of the game."""
    game, data = small
    before = attributes(game)
    store = Store(store_dir(game))
    write_kit(store)
    store.temporary().write_bytes(b"{")
    assert state(game) is State.NONE
    if job == "pack":
        assert run(game, entries(game)).completed
        assert_packed(game, data)
    else:
        assert {"resume": resume, "undo": undo}[job](game) is True
        assert_normal(game, data, before)


@pytest.mark.parametrize("leftover", ["journal.jsonl", "00000.lz4", "other"])
def test_kit_does_not_hide_that_a_manifest_is_missing(  # noqa: F811
    small, entries, leftover
):
    game, data = small
    store = Store(store_dir(game))
    write_kit(store)
    (store.path / leftover).write_bytes(b"precious")
    there = snapshot(game.library)
    for job in (state, resume, undo, lambda game: run(game, entries(game))):
        with pytest.raises(BadStore):
            job(game)
    there.pop(str(store.path.parent))  # it got the lock file
    now = snapshot(game.library)
    assert {path: now[path] for path in there} == there


# Discarding


def test_nothing_to_discard(small):  # noqa: F811
    game, data = small
    discard_archive(game)
    assert not store_dir(game).parent.exists()
    store_dir(game).parent.mkdir()
    discard_archive(game)
    assert on_disk(game) == data


@pytest.mark.parametrize("start", ["packed", "half packed", "half restored"])
def test_discarding_leaves_only_the_games_own_files(  # noqa: F811
    small, entries, with_kit, start
):
    game, data = small
    run(game, entries(game), should_stop=stop_after(2 if "half" in start else 9))
    if start == "half restored":
        resume(game)
        restore(game, stop_after(2))
    there = on_disk(game)
    (game.install_dir / "data").mkdir(exist_ok=True)
    for path in ("a.pak", "data/b.pak"):
        part_path(game.install_dir / path).write_bytes(b"half")
    store_dir(game).with_name("480.trash-0123456789abcdef").mkdir()
    discard_archive(game)
    assert state(game) is State.NONE
    assert on_disk(game) == there
    assert parts_of(game) == []
    assert os.listdir(store_dir(game).parent) == ["480.lock"]


@pytest.mark.parametrize(
    "damage",
    [
        damage_journal(b"{"),
        lambda store: (store.path / "manifest.json").write_bytes(b"{"),
        lambda store: (store.path / "manifest.json").unlink(),
        set_in_manifest(lambda manifest: manifest.update(install_dir="../x")),
        set_in_manifest(lambda manifest: manifest["files"][0].update(path="../x")),
    ],
)
def test_damaged_store_can_be_discarded(packed, damage):  # noqa: F811
    game, *_ = packed
    damage(Store(store_dir(game)))
    part = part_path(game.install_dir / "a.pak")
    part.write_bytes(b"half")
    with pytest.raises(BadStore):
        state(game)
    discard_archive(game)
    assert state(game) is State.NONE
    assert not store_dir(game).exists() and not part.exists()


def test_store_of_a_removed_game_can_be_discarded(packed):  # noqa: F811
    game, *_ = packed
    shutil.rmtree(game.install_dir)
    discard_archive(game)
    assert state(game) is State.NONE
    assert not game.install_dir.exists()


def test_discarding_follows_no_symlink(packed, tmp_path):  # noqa: F811
    game, *_ = packed
    outside = tmp_path / "outside"
    outside.mkdir()
    theirs = part_path(outside / "x")
    theirs.write_bytes(b"theirs")
    shutil.rmtree(game.install_dir / "data")
    (game.install_dir / "data").symlink_to(outside)
    discard_archive(game)
    assert theirs.exists() and not store_dir(game).exists()

    game.install_dir.rename(tmp_path / "aside")
    game.install_dir.symlink_to(outside)
    store_dir(game).mkdir()
    discard_archive(game)
    assert theirs.exists() and not store_dir(game).exists()


def test_discarding_waits_for_nobody(packed):  # noqa: F811
    game, *_ = packed
    there = snapshot(game.library)
    with Store(store_dir(game)).lock():
        with pytest.raises(Busy):
            discard_archive(game)
    assert snapshot(game.library) == there
    game.library.rename(game.library.with_name("card taken out"))
    with pytest.raises(LibraryMissing):
        discard_archive(game)


def test_sigkill_while_discarding(  # noqa: F811
    quick_tools, tiny, entries, tmp_path
):
    """Either the whole store is there, or none of it."""
    game, data, _ = tiny
    pack_tiny(game, entries)()
    part_path(game.install_dir / "a.pak").write_bytes(b"half")
    steamapps = game.library / "steamapps"
    shutil.copytree(steamapps, tmp_path / "start")
    killed, moment = True, 0
    while killed:
        killed = in_child(lambda: discard_archive(game), moment)
        if store_dir(game).exists():
            assert state(game) is State.PACKED
            assert_whole(game, data, moment)
        discard_archive(game)
        assert os.listdir(store_dir(game).parent) == ["480.lock"]
        shutil.rmtree(steamapps)
        shutil.copytree(tmp_path / "start", steamapps)
        moment += 1
    assert moment > 5


# Trash


def test_clean_trash_removes_trash_and_nothing_else(packed):  # noqa: F811
    game, data, _ = packed
    folder = store_dir(game).parent
    names = [f"{appid}.trash-0123456789abcdef" for appid in (480, 7, 99999)]
    for name in names:
        (folder / name / RESTORE_KIT).mkdir(parents=True)
        (folder / name / "00000.lz4").write_bytes(b"x")
    others = [
        "481",
        "480.trash",
        "480.trash-",
        "480.trash-0123456789abcde",
        "480.trash-0123456789abcdef0",
        "x480.trash-0123456789abcdef",
        "481.trash-0123456789ABCDEF",
        "480.trash-0123456789abcdef.bak",
    ]
    for name in others:
        (folder / name).mkdir()
    link = folder / "5.trash-0123456789abcdef"
    link.symlink_to(store_dir(game))
    clean_trash(game.library)
    assert set(os.listdir(folder)) == {"480", "480.lock", link.name, *others}
    assert_packed(game, data)


def test_clean_trash_does_not_need_or_break_a_running_job(packed):  # noqa: F811
    game, data, before = packed

    def sweep(done, total):
        clean_trash(game.library)

    assert unpack(game, None, sweep, never)
    assert_normal(game, data, before)


def test_trash_is_deleted_only_once_its_name_is_on_disk(  # noqa: F811
    packed, monkeypatch
):
    """Or a power cut could bring back a store with half of its chunks."""
    game, *_ = packed
    folder = store_dir(game).parent
    store_dir(game).rename(folder / "480.trash-0123456789abcdef")
    flushed = []
    fsync, unlink = os.fsync, os.unlink

    def note(fd):
        fsync(fd)
        flushed.append(os.fstat(fd).st_ino)

    def check(path, **kwargs):
        assert folder.stat().st_ino in flushed
        unlink(path, **kwargs)

    monkeypatch.setattr(os, "fsync", note)
    monkeypatch.setattr(os, "unlink", check)
    clean_trash(game.library)
    assert os.listdir(folder) == ["480.lock"]


def test_clean_trash_without_stores_or_library(small):  # noqa: F811
    game, _ = small
    there = snapshot(game.library)
    clean_trash(game.library)
    assert snapshot(game.library) == there
    game.library.rename(game.library.with_name("card taken out"))
    with pytest.raises(LibraryMissing):
        clean_trash(game.library)
    assert not game.library.exists()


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


def expected_end(began, job):
    """The state that a recovery from another state has to end in."""
    if began is State.NONE or (began is State.PACKED and job is undo):
        return State.NONE
    if began is State.PACKED:
        return State.PACKED
    forth = (began is State.PACKING) is (job is resume)
    return State.PACKED if forth else State.NONE


def assert_ended(game, data, before, end):
    if end is State.PACKED:
        assert_packed(game, data)
    else:
        assert state(game) is State.NONE
        assert on_disk(game) == data
        assert attributes(game) == before
        assert not store_dir(game).exists()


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

    for moment in range(0, sys.maxsize, step):
        for number, first in enumerate((resume, undo, resume, undo)):
            again()
            killed = in_child(job, moment)
            began = state(game)
            assert began in directions, moment
            assert_whole(game, data, moment)
            end = expected_end(began, first)

            if number >= 2:
                made = progress_made(game)
                in_child(lambda: first(game), moment * 7 % 149)
                assert_whole(game, data, moment)
                now = state(game)
                # Once it changed anything, its direction must be known.
                if progress_made(game) != made:
                    going = {State.PACKED: State.PACKING, State.NONE: State.RESTORING}
                    assert now in (end, going[end]), moment
                last = undo if (moment // step + number) % 2 else resume
                end = expected_end(now, last)
                assert last(game) is True
            else:
                assert first(game) is True
            assert_ended(game, data, before, end)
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


def test_sigkill_with_a_restore_kit(  # noqa: F811
    quick_tools, tiny, entries, tmp_path, with_kit
):
    """Before, while and after it is written."""
    game, data, before = tiny
    job = pack_tiny(game, entries)
    allowed = {State.NONE, State.PACKING, State.PACKED}
    check_kills(game, data, before, job, tmp_path / "start", allowed, step=2)


def test_sigkill_while_restoring(quick_tools, tiny, entries, tmp_path):  # noqa: F811
    game, data, before = tiny
    pack_tiny(game, entries)()
    allowed = {State.PACKED, State.RESTORING, State.NONE}
    moments = check_kills(
        game, data, before, lambda: restore(game), tmp_path / "start", allowed
    )
    assert moments > 80


@pytest.mark.parametrize(
    "start, job",
    [
        ("half packed", resume),
        ("half packed", undo),
        ("packed", undo),
        ("half restored", resume),
        ("half restored", undo),
        ("restored", resume),
        ("restored", undo),
    ],
)
def test_sigkill_at_every_step_of_a_recovery(  # noqa: F811
    quick_tools, tiny, entries, tmp_path, monkeypatch, start, job
):
    game, data, before = tiny
    chunks = stop_after(1) if start == "half packed" else never
    run(game, entries(game), chunk_size=3 * KB, should_stop=chunks)
    if start == "half restored":
        restore(game, stop_after(1))
    elif start == "restored":
        finish_but_keep_the_store(game, monkeypatch)
    began = state(game)
    aim = expected_end(began, job)
    allowed = {began, aim, State.PACKING if aim is State.PACKED else State.RESTORING}
    steamapps = game.library / "steamapps"
    shutil.copytree(steamapps, tmp_path / "start")
    killed = True
    moment = 0
    while killed:
        for last in (resume, undo):
            shutil.rmtree(steamapps)
            shutil.copytree(tmp_path / "start", steamapps)
            killed = in_child(lambda: job(game), moment)
            assert_whole(game, data, moment)
            now = state(game)
            assert now in allowed, moment
            assert last(game) is True
            assert_ended(game, data, before, expected_end(now, last))
        moment += 1
    assert moment > (5 if start == "restored" and job is resume else 40)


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

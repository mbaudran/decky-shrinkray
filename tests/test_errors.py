"""What the errors tell, so that the interface can explain them."""

import errno
import os
import re
import signal
from pathlib import Path

import pytest
from test_pack import (
    KB,
    MB,
    OLD,
    Usage,
    full_disk,
    never,
    on_disk,
    quiet,
    rewrite,
    room_for_kit,
    run,
    stop_after,
)
from test_pack import resume as pack_again
from test_pack import small  # noqa: F401
from test_recover import undo
from test_unpack import (
    SPLIT,
    alter,
    assert_restored,
    chunks_of,
    flip,
    make_uncovered,
    packed,  # noqa: F401
    restore,
    roomy_drive,  # noqa: F401
)

from shrinkray_engine import methods, recover
from shrinkray_engine import pack as pack_module
from shrinkray_engine.estimate import estimate
from shrinkray_engine.methods import METHODS, compress, decompress
from shrinkray_engine.model import (
    ChangeReason,
    Damaged,
    DriveError,
    EngineError,
    LibraryMissing,
    NoSpace,
    SourceChanged,
    ToolFailed,
    ToolMissing,
)
from shrinkray_engine.pack import continue_pack, pack
from shrinkray_engine.space import space_needed
from shrinkray_engine.store import Store, store_dir
from shrinkray_engine.unpack import unpack

UPDATED = ChangeReason.UPDATED
MISSING = ChangeReason.MISSING
CAME_BACK = ChangeReason.CAME_BACK
CONTENT = ChangeReason.CONTENT


def once(action):
    """A progress that does something the first time it is told anything."""
    left = [action]

    def progress(done, total):
        if left:
            left.pop()()

    return progress


def assert_changed(caught, path, reason):
    assert (caught.value.path, caught.value.reason) == (path, reason)
    assert path in str(caught.value)


# SourceChanged


@pytest.mark.parametrize("reason", [UPDATED, MISSING])
@pytest.mark.parametrize("moment", ["before", "at the start", "while reading"])
def test_file_that_changed_while_compressing(
    small, entries, reason, moment  # noqa: F811
):
    game, _ = small
    listed = entries(game, "a.pak")
    target = game.install_dir / "a.pak"

    def change():
        if reason is MISSING:
            target.unlink()
        else:
            os.utime(target, (OLD + 1, OLD + 1))

    with pytest.raises(SourceChanged) as caught:
        if moment == "before":
            change()
            run(game, listed)
        elif moment == "while reading":
            run(game, listed, progress=once(change))
        else:

            def change_and_go_on():
                if target.exists() and target.stat().st_mtime == OLD:
                    change()
                return False

            run(game, listed, should_stop=change_and_go_on)
    assert_changed(caught, "a.pak", reason)


def test_file_that_goes_as_it_is_opened(small, entries, monkeypatch):  # noqa: F811
    game, _ = small

    def opening(path, *args):
        if os.path.basename(path) == "a.pak":
            os.unlink(path)
        return open(path, *args)

    monkeypatch.setattr(pack_module, "open", opening, raising=False)
    with pytest.raises(SourceChanged) as caught:
        run(game, entries(game, "a.pak"))
    assert_changed(caught, "a.pak", MISSING)


def test_file_that_came_back(small, entries):  # noqa: F811
    game, data = small
    path = "-c 'q\" é.pak"

    def reinstall(done, total):
        if done == total:
            rewrite(game.install_dir / path, data[path])

    with pytest.raises(SourceChanged) as caught:
        run(game, entries(game), progress=reinstall)
    assert_changed(caught, path, CAME_BACK)


def test_file_with_other_content(packed):  # noqa: F811
    game, data, before = packed
    target = game.install_dir / "a.pak"
    rewrite(target, data["a.pak"])
    os.utime(target, ns=(1, before["a.pak"][1]))
    alter(target)
    with pytest.raises(SourceChanged) as caught:
        pack_again(game)
    assert_changed(caught, "a.pak", CONTENT)


@pytest.mark.parametrize("reason", [UPDATED, MISSING])
def test_file_that_changed_while_restoring(packed, reason):  # noqa: F811
    game, data, _ = packed
    make_uncovered(game)
    target = game.install_dir / SPLIT

    def change():
        target.unlink()
        if reason is UPDATED:
            target.write_bytes(b"again")

    with pytest.raises(SourceChanged) as caught:
        restore(game, progress=once(change))
    assert_changed(caught, SPLIT, reason)


@pytest.mark.parametrize("reason", [UPDATED, MISSING])
def test_file_that_changed_before_it_was_accepted(  # noqa: F811
    packed, monkeypatch, tmp_path, reason
):
    game, data, _ = packed
    target = game.install_dir / "a.pak"
    rewrite(target, data["a.pak"], OLD + 99)
    real = Store.append

    def change(store, event):
        real(store, event)
        if event["event"] == "started":
            target.rename(tmp_path / "aside")
            if reason is UPDATED:
                target.symlink_to(tmp_path / "aside")

    monkeypatch.setattr(Store, "append", change)
    with pytest.raises(SourceChanged) as caught:
        restore(game)
    assert_changed(caught, "a.pak", reason)


def test_folder_that_was_replaced_names_a_file(  # noqa: F811
    packed, monkeypatch, tmp_path
):
    game, *_ = packed
    real = Store.append

    def swap(store, event):
        real(store, event)
        if event["event"] == "started":
            (game.install_dir / "data").rename(tmp_path / "aside")
            (game.install_dir / "data").symlink_to(tmp_path / "aside")

    monkeypatch.setattr(Store, "append", swap)
    with pytest.raises(SourceChanged) as caught:
        restore(game)
    assert_changed(caught, "data/b.pak", UPDATED)


# NoSpace


def test_no_space_tells_how_much_if_it_is_known(  # noqa: F811
    small, entries, monkeypatch
):
    game, _ = small
    listed = entries(game)
    monkeypatch.setattr(
        pack_module.shutil, "disk_usage", lambda path: Usage(MB, 0, 9 * KB)
    )
    with pytest.raises(NoSpace) as caught:
        run(game, listed, expected_ratio=0.50001)
    needed = 76802 + room_for_kit(game)  # the ratio's part is rounded up
    assert caught.value.needed == needed
    assert caught.value.free == 9 * KB
    assert str(needed) in str(caught.value)


def test_no_space_to_restore_tells_how_much(packed, monkeypatch):  # noqa: F811
    game, *_ = packed
    needed = space_needed(Store(store_dir(game)))
    monkeypatch.setattr(
        pack_module.shutil, "disk_usage", lambda path: Usage(MB, 0, 9 * KB)
    )
    with pytest.raises(NoSpace) as caught:
        restore(game)
    assert (caught.value.needed, caught.value.free) == (needed, 9 * KB)


def test_no_space_during_a_job_does_not_know(packed, monkeypatch):  # noqa: F811
    game, *_ = packed
    monkeypatch.setattr(os, "pwrite", full_disk)
    with pytest.raises(NoSpace) as caught:
        restore(game)
    assert (caught.value.needed, caught.value.free) == (None, None)
    assert caught.value.__cause__.errno == errno.ENOSPC


# Damaged, and the tools


def tool_that(monkeypatch, tmp_path, script):
    tool = tmp_path / "tool"
    tool.write_text(f"#!/bin/sh\n{script}\n")
    tool.chmod(0o755)
    monkeypatch.setattr(methods, "find_tool", lambda name, bin_dir: tool)


@pytest.mark.parametrize("job", ["restore", "pack again"])
@pytest.mark.parametrize("what", ["corrupt", "killed", "gone"])
def test_damage_tells_what_was_behind_it(  # noqa: F811
    packed, monkeypatch, tmp_path, job, what
):
    game, data, before = packed
    chunk = Store(store_dir(game)).chunk_path("00001.lz4")
    if job == "pack again":  # b.pak is not there, so it can't be made again
        rewrite(game.install_dir / "a.pak", data["a.pak"])
        os.utime(game.install_dir / "a.pak", ns=(1, before["a.pak"][1]))
    with monkeypatch.context() as patch:
        if what == "corrupt":
            flip(chunk)
        elif what == "killed":
            tool_that(patch, tmp_path, "kill -9 $$")
        else:
            chunk.rename(tmp_path / "aside")
        with pytest.raises(Damaged) as caught:
            restore(game) if job == "restore" else pack_again(game)
    cause = caught.value.__cause__
    if what == "gone":
        assert cause is None
    elif what == "killed":
        assert isinstance(cause, ToolFailed)
        assert cause.killed and cause.status == -signal.SIGKILL
    else:  # noticed by the tool, or by the hash
        assert cause is None or not cause.killed


@pytest.mark.parametrize("exit_status", [126, 127])
def test_tool_that_cannot_be_run_is_missing(
    tmp_path, monkeypatch, exit_status
):
    """This is how nice, or the system's loader, says so."""
    chunk = tmp_path / "chunk"
    compress(METHODS["fast"], [b"abc"], chunk, None)
    tool_that(monkeypatch, tmp_path, f"exit {exit_status}")
    with pytest.raises(ToolMissing):
        list(decompress(METHODS["fast"], chunk, None))
    with pytest.raises(ToolMissing):
        compress(METHODS["fast"], [b"abc"], tmp_path / "other", None)


@pytest.mark.parametrize("missing", ["tool", "nice"])
def test_tool_that_goes_during_a_job_is_not_damage(  # noqa: F811
    packed, monkeypatch, tmp_path, missing
):
    game, data, before = packed
    chunks = chunks_of(game)
    with monkeypatch.context() as patch:
        if missing == "tool":
            patch.setattr(methods, "find_tool", lambda *args: tmp_path / "gone")
        else:
            patch.setattr(methods, "find_tool", lambda *args: "/bin/cat")
            patch.setenv("PATH", "/nonexistent")
        with pytest.raises(ToolMissing):
            restore(game)
    assert chunks_of(game) == chunks
    assert restore(game)
    assert_restored(game, data, before)


# DriveError


FAULTS = [errno.EIO, errno.EROFS, errno.EACCES]


def failing_with(code):
    def fail(*args, **kwargs):
        raise OSError(code, "a fault")

    return fail


PUBLIC = {
    "estimate": lambda game, listed: estimate(game, listed, None, quiet, never),
    "pack": lambda game, listed: run(game, listed),
    "continue_pack": lambda game, listed: pack_again(game),
    "unpack": lambda game, listed: restore(game),
    "resume": lambda game, listed: recover.resume(game, None, quiet, never),
    "undo": lambda game, listed: undo(game),
    "inspect": lambda game, listed: recover.inspect(store_dir(game)),
    "space_needed": lambda game, listed: space_needed(Store(store_dir(game))),
}


def prepare(game, listed, name):
    if name in ("continue_pack", "resume"):
        run(game, listed, should_stop=stop_after(2))
    elif name not in ("pack", "estimate"):
        run(game, listed)


@pytest.mark.parametrize("code", FAULTS)
@pytest.mark.parametrize("name", PUBLIC)
def test_faults_of_the_drive_are_one_error(  # noqa: F811
    small, entries, monkeypatch, name, code
):
    game, data = small
    listed = entries(game)
    prepare(game, listed, name)
    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", failing_with(code))
        patch.setattr(os, "lstat", failing_with(code))
        patch.setattr(Store, "events", failing_with(code))
        with pytest.raises(DriveError, match="a fault") as caught:
            PUBLIC[name](game, listed)
    assert isinstance(caught.value, EngineError)
    assert isinstance(caught.value.__cause__, OSError)
    assert caught.value.__cause__.errno == code
    if name == "pack":
        assert on_disk(game) == data
        assert not store_dir(game).exists()


@pytest.mark.parametrize("name", ["pack", "continue_pack", "unpack", "resume", "undo"])
def test_missing_library_and_full_drive_come_before_drive_error(  # noqa: F811
    small, entries, monkeypatch, name
):
    game, _ = small
    listed = entries(game)
    prepare(game, listed, name)
    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", full_disk)
        with pytest.raises(NoSpace):
            PUBLIC[name](game, listed)

    def fail(fd):
        if game.library.exists():
            game.library.rename(game.library.with_name("card taken out"))
        raise OSError(errno.EIO, "a fault")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(LibraryMissing):
        PUBLIC[name](game, listed)


@pytest.mark.parametrize("job", [pack, continue_pack, unpack])
def test_mistakes_in_the_code_are_not_hidden(small, entries, job):  # noqa: F811
    game, _ = small

    def broken(done, total):
        raise TypeError("a mistake")

    if job is pack:
        with pytest.raises(TypeError, match="a mistake"):
            run(game, entries(game), progress=broken)
        assert not list(store_dir(game).glob("*.tmp"))
        return
    chunks = stop_after(2) if job is continue_pack else never
    run(game, entries(game), should_stop=chunks)
    with pytest.raises(TypeError, match="a mistake"):
        job(game, None, broken, never)


def test_every_change_has_a_reason():
    folder = Path(pack_module.__file__).parent
    source = "".join(path.read_text() for path in folder.glob("*.py"))
    raised = re.findall(r"raise SourceChanged\(.*", source)
    assert len(raised) > 10
    assert all("ChangeReason." in line for line in raised)

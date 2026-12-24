"""Turning back a compression on a drive that had just enough room for it."""

import shutil

import pytest
from test_pack import (
    KB,
    MB,
    OLD,
    Killed,
    Usage,
    content,
    kill_at,
    never,
    on_disk,
    quiet,
    room_for_kit,
    run,
)
from test_pack import small  # noqa: F401
from test_pack import stop_after
from test_recover import state, undo
from test_unpack import (
    GB,
    RESTORE_STEPS,
    SPLIT,
    assert_restored,
    attributes,
    chunks_of,
    quick_tools,  # noqa: F401
)

from shrinkray_engine import recover
from shrinkray_engine.model import NoSpace
from shrinkray_engine.recover import State
from shrinkray_engine.space import space_needed
from shrinkray_engine.store import RESTORE_KIT, Store, store_dir

NOTES = 4 * KB  # for the manifest and the journal


class Drive:
    """A drive that holds a library and little more."""

    def __init__(self, library, free):
        self.library = library
        self.size = self.used() + free
        self.least = free

    def used(self):
        """Like kit_size, this counts whole blocks for the files of a kit."""
        used = 0
        for path in self.library.rglob("*"):
            info = path.lstat()
            if path.is_file() and info.st_nlink == 1:
                in_kit = RESTORE_KIT in path.parts
                used += -(-info.st_size // 4096) * 4096 if in_kit else info.st_size
        return used

    def free(self):
        return self.size - self.used()

    def watch(self, done, total):
        self.least = min(self.least, self.free())
        assert self.least >= 0, "the drive is more than full"


@pytest.fixture
def drive_with(small, monkeypatch):  # noqa: F811
    def build(free):
        drive = Drive(small[0].library, free)
        monkeypatch.setattr(
            shutil, "disk_usage", lambda path: Usage(drive.size, 0, drive.free())
        )
        return drive

    return build


def room_for_packing(small, entries, drive_with):  # noqa: F811
    """The least the small game's compression needs, beside its restore kit."""
    game, _ = small
    drive = drive_with(MB)
    started_with = drive.free()
    copy = game.library.with_name("copy")
    shutil.copytree(game.library, copy)
    assert run(game, entries(game), progress=drive.watch).completed
    shutil.rmtree(game.library)
    copy.rename(game.library)
    return started_with - drive.least - room_for_kit(game)


@pytest.mark.parametrize("room", ["what pack asks for", "the least that will do"])
@pytest.mark.parametrize("chunks", range(5))
@pytest.mark.parametrize("stop_undo", [None, 0, 1, 2, 3])
def test_stopped_compression_is_undone(
    small, entries, drive_with, room, chunks, stop_undo  # noqa: F811
):
    """At every chunk boundary. Chunks 2 to 4 hold a split file."""
    game, data = small
    before = attributes(game)
    largest = len(data[SPLIT])
    if room == "what pack asks for":
        free = largest
    else:
        free = max(room_for_packing(small, entries, drive_with), 64 * KB)
        assert free < largest * 0.7
    drive = drive_with(free + NOTES + room_for_kit(game))
    result = run(
        game,
        entries(game),
        should_stop=stop_after(chunks),
        progress=drive.watch,
        expected_ratio=free / largest,
    )
    assert not result.completed
    assert len(chunks_of(game)) == chunks

    if stop_undo is not None:
        recover.undo(game, None, drive.watch, stop_after(stop_undo))
        if state(game) is State.RESTORING:  # it goes on by the same rule
            assert space_needed(Store(store_dir(game))) <= drive.free()
            assert recover.resume(game, None, drive.watch, never)
        else:
            assert undo(game)
    else:
        assert recover.undo(game, None, drive.watch, never)
    assert_restored(game, data, before)


def test_compression_killed_at_any_moment_is_undone(
    small, entries, drive_with, quick_tools, monkeypatch, tmp_path  # noqa: F811
):
    game, data = small
    before = attributes(game)
    listed = entries(game)
    drive = drive_with(len(data[SPLIT]) + NOTES + room_for_kit(game))
    steamapps = game.library / "steamapps"
    shutil.copytree(steamapps, tmp_path / "start")
    moment = 0
    killed = True
    while killed:
        killed = False
        with monkeypatch.context() as patch:
            kill_at(patch, moment, RESTORE_STEPS)
            try:
                run(game, listed, progress=drive.watch)
            except Killed:
                killed = True
        if state(game) is State.PACKED:  # killed when all was done
            with pytest.raises(NoSpace):
                undo(game)
        elif killed:
            assert recover.undo(game, None, drive.watch, never)
            assert on_disk(game) == data
            assert attributes(game) == before
        shutil.rmtree(steamapps)
        shutil.copytree(tmp_path / "start", steamapps)
        moment += 1
    assert moment > 40


def test_finished_compression_keeps_the_margin(
    small, entries, drive_with  # noqa: F811
):
    game, data = small
    before = attributes(game)
    drive = drive_with(GB)
    assert run(game, entries(game), progress=drive.watch).completed
    needed = space_needed(Store(store_dir(game)))
    assert needed > GB
    drive.size += needed - drive.free() - 1
    with pytest.raises(NoSpace):
        undo(game)
    drive.size += 1
    assert undo(game, stop_after(1)) is False

    # Going on with it asks for the margin again.
    needed = space_needed(Store(store_dir(game)))
    assert needed > GB
    drive.size += needed - drive.free() - 1
    with pytest.raises(NoSpace):
        recover.resume(game, None, quiet, never)
    drive.size += 1
    assert recover.resume(game, None, quiet, never)
    assert_restored(game, data, before)


def test_stopped_undo_of_a_restore_is_turned_back_without_the_margin(
    small, entries, drive_with  # noqa: F811
):
    """The latest compression is the one that counts, and it never finished."""
    game, data = small
    before = attributes(game)
    drive = drive_with(9 * GB)
    assert run(game, entries(game)).completed
    assert undo(game, stop_after(4)) is False
    drive.size -= drive.free() - len(data[SPLIT]) - NOTES
    # The split file is still in its chunks, and the first ones are made again.
    assert undo(game, stop_after(1)) is False
    assert recover.undo(game, None, drive.watch, never)
    assert_restored(game, data, before)


def test_too_little_space_is_still_noticed_before_anything_changes(
    small, entries, drive_with  # noqa: F811
):
    game, data = small
    drive = drive_with(MB)
    assert not run(game, entries(game), should_stop=stop_after(2)).completed
    needed = space_needed(Store(store_dir(game)))
    assert 0 < needed <= sum(map(len, data.values()))
    drive.size -= drive.free() - needed + 1
    events = Store(store_dir(game)).events()
    with pytest.raises(NoSpace, match=str(needed)):
        undo(game)
    assert Store(store_dir(game)).events() == events
    drive.size += 1
    assert undo(game)
    assert on_disk(game) == data


def test_split_file_is_given_back_first_if_it_was_packed_last(
    fake_game, entries, monkeypatch
):
    """Room saved by the first file was used for the second, so it comes last."""
    data = {
        "a.pak": content(1, 60 * KB),
        "split.pak": content(2, 150 * KB),
        "z.pak": content(3, 60 * KB),
    }
    game = fake_game({path: (body, OLD) for path, body in data.items()})
    before = attributes(game)
    drive = Drive(game.library, 64 * KB + NOTES + room_for_kit(game))
    monkeypatch.setattr(shutil, "disk_usage", lambda path: Usage(0, 0, drive.free()))
    # The ratio was estimated too low: the split file needs 75 KB by itself.
    result = run(
        game,
        entries(game),
        should_stop=stop_after(4),
        progress=drive.watch,
        expected_ratio=0.4,
    )
    assert not result.completed and set(on_disk(game)) == {"z.pak"}
    assert recover.undo(game, None, drive.watch, never)
    assert_restored(game, data, before)


def test_chunks_that_only_have_to_go_are_deleted_first(
    fake_game, entries, monkeypatch
):
    data = {
        "a-split.pak": content(1, 150 * KB),
        "y.pak": content(2, 60 * KB),
        "z.pak": content(3, 60 * KB),
    }
    game = fake_game({path: (body, OLD) for path, body in data.items()})
    before = attributes(game)
    drive = Drive(game.library, 9 * GB)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: Usage(0, 0, drive.free()))
    assert run(game, entries(game)).completed
    assert undo(game, stop_after(3)) is False
    assert undo(game, stop_after(2)) is False
    assert set(on_disk(game)) == {"a-split.pak"}
    assert len(chunks_of(game)) == 4  # two of the split file, whose rest is there
    drive.size -= drive.free() - 30 * KB  # not enough for y or z
    assert recover.undo(game, None, drive.watch, never)
    assert_restored(game, data, before)

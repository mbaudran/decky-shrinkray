import errno
import hashlib
import os
import shutil
import stat
import sys

import pytest
from test_pack import (
    KB,
    MB,
    OLD,
    STEPS,
    Killed,
    Usage,
    content,
    full_disk,
    kill_at,
    names,
    never,
    on_disk,
    quiet,
    recoverable,
    resume,
    rewrite,
    run,
    small,  # noqa: F401
    stop_after,
)

from shrinkray_engine import store as store_module
from shrinkray_engine import unpack as unpack_module
from shrinkray_engine.manifest import chunk_pieces
from shrinkray_engine.methods import METHODS, compress
from shrinkray_engine.model import (
    BadStore,
    Busy,
    Conflict,
    Damaged,
    InstallFolderMissing,
    LibraryMissing,
    NoSpace,
    SourceChanged,
    ToolMissing,
    UnsafePath,
)
from shrinkray_engine.paths import PART_NAME, part_path
from shrinkray_engine.store import Store, store_dir
from shrinkray_engine.unpack import space_needed, unpack

GB = 1 << 30
SPLIT = "data/deep/split.pak"
QUOTED = "-c 'q\" é.pak"
# Chunks of the small game: 0 is QUOTED, 1 is a.pak and b.pak, 2 to 4 SPLIT.


@pytest.fixture(autouse=True)
def roomy_drive(monkeypatch):
    """The tests must not depend on how full the drive is."""
    monkeypatch.setattr(
        shutil, "disk_usage", lambda path: Usage(9 * GB, 0, 9 * GB)
    )


def restore(game, should_stop=never, progress=quiet):
    return unpack(game, None, progress, should_stop)


def attributes(game):
    found = {}
    for path in on_disk(game):
        info = os.lstat(game.install_dir / path)
        mode = stat.S_IMODE(info.st_mode)
        found[path] = (mode, info.st_mtime_ns, info.st_nlink)
    return found


def chunks_of(game):
    return sorted(path.name for path in store_dir(game).glob("*.lz4"))


def parts_of(game):
    return [p for p in game.install_dir.rglob("*") if PART_NAME.fullmatch(p.name)]


@pytest.fixture
def packed(small, entries):  # noqa: F811
    """The small game, compressed, with attributes worth restoring."""
    game, data = small
    for number, path in enumerate(sorted(data)):
        os.utime(game.install_dir / path, ns=(1, OLD * 10**9 + 123456789 + number))
        os.chmod(game.install_dir / path, (0o644, 0o755, 0o600, 0o444)[number])
    before = attributes(game)
    assert run(game, entries(game)).completed
    assert on_disk(game) == {}
    assert len(chunks_of(game)) == 5
    return game, data, before


def assert_restored(game, data, before):
    assert on_disk(game) == data
    assert attributes(game) == before
    assert not store_dir(game).exists()
    assert os.listdir(store_dir(game).parent) == ["480.lock"]


@pytest.mark.parametrize("method_id", list(METHODS))
def test_everything_comes_back_as_it_was(fake_game, entries, method_id):
    data = {
        "big.pak": content(1, 3 * MB + MB // 2),
        "data/one.pak": content(2, MB // 4),
        "data/save.dat": b"progress",
    }
    game = fake_game({path: (body, OLD) for path, body in data.items()})
    os.utime(game.install_dir / "big.pak", ns=(1, OLD * 10**9 + 987654321))
    os.chmod(game.install_dir / "big.pak", 0o755)
    os.chmod(game.install_dir / "data/one.pak", 0o440)
    before = attributes(game)
    chosen = entries(game, "big.pak", "data/one.pak")
    run(game, chosen, METHODS[method_id], chunk_size=MB)
    steps = []

    assert restore(game, progress=lambda *step: steps.append(step)) is True

    assert_restored(game, data, before)
    total = sum(file.size for file in chosen)
    assert steps == sorted(steps) and steps[-1] == (total, total)


def test_journal_tells_what_happened(packed, monkeypatch):
    game, *_ = packed
    before = len(Store(store_dir(game)).events())
    seen = []
    real = Store.remove
    monkeypatch.setattr(
        Store, "remove", lambda store: (seen.extend(store.events()), real(store))
    )
    restore(game)

    def dropped(number):
        return {"event": "dropped", "chunk": f"0000{number}.lz4"}

    def back(path):
        return {"event": "restored", "path": path}

    assert seen[before:] == [
        {"event": "started", "job": "unpack"},
        back(QUOTED),
        dropped(0),
        back("a.pak"),
        back("data/b.pak"),
        dropped(1),
        back(SPLIT),
        dropped(2),
        dropped(3),
        dropped(4),
        {"event": "done", "job": "unpack"},
    ]


def test_every_step_is_on_disk_before_the_deletion(packed, monkeypatch):
    game, *_ = packed
    store = Store(store_dir(game))
    (game.install_dir / "data").rename(game.library / "aside")
    log = []
    deep = game.install_dir / "data" / "deep"

    def name_of(inode):
        known = {store.path / "journal.jsonl": "journal", deep: "folder"}
        known[deep.parent] = "folder above"
        for path, name in known.items():
            if path.exists() and path.stat().st_ino == inode:
                return name
        return "part" if any(p.stat().st_ino == inode for p in parts_of(game)) else ""

    def record(name, describe):
        real = getattr(os, name)

        def wrapper(*args, **kwargs):
            entry = describe(*args)
            result = real(*args, **kwargs)
            log.append(entry)
            return result

        monkeypatch.setattr(os, name, wrapper)

    def plain(path):
        name = os.path.basename(path)
        return "part" if PART_NAME.fullmatch(name) else name

    record("fsync", lambda fd: f"fsync {name_of(os.fstat(fd).st_ino)}")
    record("mkdir", lambda path, *mode: f"mkdir {plain(path)}")
    record("fchmod", lambda fd, mode: "fchmod")
    record("utime", lambda fd, **kwargs: "utime")
    record("link", lambda a, b: f"link {plain(a)} {plain(b)}")
    record("unlink", lambda path, **kwargs: f"unlink {plain(path)}")

    restore(game)

    start = log.index("mkdir deep")
    end = log.index("unlink 00004.lz4")
    assert log[start : end + 1] == [
        "mkdir deep",
        "fsync folder above",
        "fchmod",
        "utime",
        "fsync part",
        "link part split.pak",
        "unlink part",
        "fsync folder",
        "fsync journal",  # restored
        "fsync journal",  # dropped
        "unlink 00002.lz4",
        "fsync journal",
        "unlink 00003.lz4",
        "fsync journal",
        "unlink 00004.lz4",
    ]


# Files that are already there


def test_other_files_are_all_listed_and_nothing_changes(packed):
    game, data, _ = packed
    rewrite(game.install_dir / "a.pak", b"from Steam")
    rewrite(game.install_dir / "data/b.pak", data["data/b.pak"][::-1], OLD + 5)
    (game.install_dir / QUOTED).symlink_to("a.pak")
    (game.install_dir / SPLIT).mkdir()
    there = on_disk(game)
    chunks = chunks_of(game)
    events = names(game)

    with pytest.raises(Conflict) as caught:
        restore(game)

    assert sorted(caught.value.paths) == sorted(data)
    assert on_disk(game) == there
    assert chunks_of(game) == chunks
    assert names(game) == events


def test_one_conflict_holds_back_the_other_files(packed):
    game, data, before = packed
    rewrite(game.install_dir / "data/b.pak", b"from Steam")
    with pytest.raises(Conflict) as caught:
        restore(game)
    assert caught.value.paths == ["data/b.pak"]
    assert on_disk(game) == {"data/b.pak": b"from Steam"}

    (game.install_dir / "data/b.pak").unlink()
    assert restore(game)
    assert_restored(game, data, before)


def test_identical_files_are_not_written_again(packed):
    game, data, before = packed
    inodes = {}
    for path in ("a.pak", SPLIT):
        rewrite(game.install_dir / path, data[path], OLD + 99)
        inodes[path] = os.stat(game.install_dir / path).st_ino
    assert restore(game)
    assert_restored(game, data, before)
    for path, inode in inodes.items():
        assert os.stat(game.install_dir / path).st_ino == inode


def test_original_with_another_mode_gets_its_mode_back(packed):
    game, data, before = packed
    target = game.install_dir / "a.pak"
    target.write_bytes(data["a.pak"])
    os.utime(target, ns=(1, before["a.pak"][1]))
    target.chmod(0o700)
    assert restore(game)
    assert_restored(game, data, before)


@pytest.mark.parametrize("mtime", ["the original's", "another"])
def test_files_already_there_are_flushed_before_the_deletion(
    packed, monkeypatch, mtime
):
    """A killed run, or Steam, may not have flushed them or their folders."""
    game, data, before = packed
    target = game.install_dir / SPLIT
    rewrite(target, data[SPLIT], OLD + 99)
    if mtime != "another":
        os.utime(target, ns=(1, before[SPLIT][1]))
    needed = {target.stat().st_ino: "file"}
    folder = target.parent
    while folder.name != "steamapps":
        needed[folder.stat().st_ino] = folder.name
        folder = folder.parent
    left_at_deletion = []
    fsync, unlink = os.fsync, os.unlink

    def note_fsync(fd):
        fsync(fd)
        needed.pop(os.fstat(fd).st_ino, None)

    def note_unlink(path, **kwargs):
        if os.path.basename(path) == "00002.lz4":
            left_at_deletion.append(dict(needed))
        unlink(path, **kwargs)

    monkeypatch.setattr(os, "fsync", note_fsync)
    monkeypatch.setattr(os, "unlink", note_unlink)
    assert restore(game)
    assert left_at_deletion == [{}]


def test_identical_files_are_ready_for_a_pack_before_the_first_stop(packed):
    """A pack refuses another mtime, so a stopped restore must not leave it."""
    game, data, _ = packed
    rewrite(game.install_dir / SPLIT, data[SPLIT], OLD + 99)
    rewrite(game.install_dir / "a.pak", data["a.pak"], OLD + 99)

    def after_the_comparison():
        return names(game)[-1] != "done"

    assert restore(game, after_the_comparison) is False
    assert len(chunks_of(game)) == 5
    assert resume(game).completed
    assert recoverable(game) == data


def test_hashes_of_dropped_chunks_still_recognise_a_file(packed):
    """The files were copied to another card, which changed every mtime."""
    game, data, before = packed
    assert restore(game, stop_after(1)) is False
    assert "00000.lz4" not in chunks_of(game)
    os.utime(game.install_dir / QUOTED, (OLD + 7, OLD + 7))
    assert restore(game)
    assert_restored(game, data, before)


def test_file_swapped_after_it_was_recognised(packed, monkeypatch):
    game, data, _ = packed
    target = game.install_dir / "a.pak"
    rewrite(target, data["a.pak"], OLD + 99)
    real = Store.append

    def swap(store, event):
        real(store, event)
        if event["event"] == "started":
            rewrite(target, b"B" * len(data["a.pak"]), OLD + 99)

    monkeypatch.setattr(Store, "append", swap)
    with pytest.raises(SourceChanged, match="a.pak"):
        restore(game)
    assert target.read_bytes() == b"B" * len(data["a.pak"])
    assert len(chunks_of(game)) == 5


def test_file_swapped_as_it_is_compared(packed, monkeypatch, tmp_path):
    """The file that is compared must be the file that is there.

    Swapping the whole folder leaves no trace on the real file itself.
    """
    game, data, _ = packed
    folder = game.install_dir / "data"
    other = tmp_path / "other"
    other.mkdir()
    rewrite(other / "b.pak", data["data/b.pak"], OLD + 99)
    folder.mkdir(exist_ok=True)
    rewrite(folder / "b.pak", b"B" * len(data["data/b.pak"]), OLD + 99)
    real = os.open

    def swapping_open(path, *args, **kwargs):
        if os.fspath(path) != str(folder / "b.pak"):
            return real(path, *args, **kwargs)
        folder.rename(tmp_path / "aside")
        other.rename(folder)
        fd = real(path, *args, **kwargs)
        folder.rename(other)
        (tmp_path / "aside").rename(folder)
        return fd

    monkeypatch.setattr(os, "open", swapping_open)
    with pytest.raises(Conflict):
        restore(game)
    assert len(chunks_of(game)) == 5


def test_file_that_appears_during_the_job_is_not_replaced(packed):
    game, data, _ = packed
    target = game.install_dir / "a.pak"

    def reinstall(done, total):
        if len(data[QUOTED]) < done and not target.exists():
            target.write_bytes(b"from Steam")

    with pytest.raises(Conflict) as caught:
        restore(game, progress=reinstall)
    assert caught.value.paths == ["a.pak"]
    assert target.read_bytes() == b"from Steam"
    assert not parts_of(game)
    assert "00001.lz4" in chunks_of(game)


@pytest.mark.parametrize("change", ["removed", "replaced"])
def test_chunk_is_kept_if_a_file_is_lost_again(packed, monkeypatch, change):
    game, data, _ = packed
    target = game.install_dir / "a.pak"
    real = Store.append

    def meddle(store, event):
        real(store, event)
        if event == {"event": "restored", "path": "data/b.pak"}:
            target.unlink()
            if change == "replaced":
                target.write_bytes(b"new")

    with monkeypatch.context() as patch:
        patch.setattr(Store, "append", meddle)
        with pytest.raises(SourceChanged, match="a.pak"):
            restore(game)
    assert "00001.lz4" in chunks_of(game)
    if change == "removed":
        assert restore(game)
        assert on_disk(game) == data


def test_unreadable_original_that_was_never_packed(  # noqa: F811
    small, entries, monkeypatch  # noqa: F811
):
    """Compressing stops at it, and undoing that must not stop there too."""
    game, data = small
    target = game.install_dir / QUOTED
    target.chmod(0)
    with pytest.raises(PermissionError):
        run(game, entries(game))
    synced = []
    monkeypatch.setattr(os, "sync", lambda: synced.append(1))
    assert restore(game)
    assert synced
    target.chmod(0o644)
    assert on_disk(game) == data


# Undoing a pack


@pytest.mark.parametrize("chunks", range(5))
def test_half_finished_pack_is_undone(small, entries, chunks):  # noqa: F811
    game, data = small
    before = attributes(game)
    inodes = {p: os.stat(game.install_dir / p).st_ino for p in data}
    run(game, entries(game), should_stop=stop_after(chunks))
    kept = on_disk(game)
    assert restore(game)
    assert_restored(game, data, before)
    for path in kept:
        assert os.stat(game.install_dir / path).st_ino == inodes[path]


def test_original_never_fully_in_good_chunks_is_accepted(small, entries):  # noqa: F811
    """Its size and mtime match. There is no second copy to compare with."""
    game, data = small
    run(game, entries(game, SPLIT), should_stop=stop_after(1))
    assert restore(game)
    assert on_disk(game) == data


def test_changed_file_without_a_full_copy_is_a_conflict(small, entries):  # noqa: F811
    game, data = small
    run(game, entries(game, SPLIT), should_stop=stop_after(1))
    rewrite(game.install_dir / SPLIT, data[SPLIT], OLD + 1)
    with pytest.raises(Conflict):
        restore(game)
    assert on_disk(game) == data


# Damage


@pytest.mark.parametrize("damage", ["flipped", "cut", "gone", "another", "tool"])
def test_damaged_chunk_is_named_and_everything_kept(packed, monkeypatch, damage):
    game, data, _ = packed
    store = Store(store_dir(game))
    path = store.chunk_path("00002.lz4")
    good = path.read_bytes()
    if damage == "flipped":
        middle = len(good) // 4
        path.write_bytes(
            good[:middle] + bytes([good[middle] ^ 255]) + good[middle + 1 :]
        )
    elif damage == "cut":
        path.write_bytes(good[:-20])
    elif damage == "gone":
        path.unlink()
    elif damage == "another":
        event = {**store.verified()["00002.lz4"], "piece_hashes": ["0" * 64]}
        store.append(event)
    chunks = chunks_of(game)

    def failing(method, src, bin_dir):
        if src.name == "00002.lz4":
            yield data[SPLIT][: 10 * KB]
            raise store_module.ToolFailed("exit 1")
        yield from real(method, src, bin_dir)

    real = store_module.decompress
    with monkeypatch.context() as patch:
        if damage == "tool":
            patch.setattr(store_module, "decompress", failing)
        with pytest.raises(Damaged) as caught:
            restore(game)

    assert caught.value.chunk == "00002.lz4"
    assert SPLIT not in on_disk(game)
    assert not parts_of(game)
    assert [c for c in chunks if c >= "00002"] == [
        c for c in chunks_of(game) if c >= "00002"
    ]


def test_damage_in_the_last_piece_publishes_nothing(packed):
    game, data, _ = packed
    store = Store(store_dir(game))
    event = store.verified()["00004.lz4"]
    store.append({**event, "piece_hashes": ["0" * 64]})
    with pytest.raises(Damaged) as caught:
        restore(game)
    assert caught.value.chunk == "00004.lz4"
    assert set(on_disk(game)) == set(data) - {SPLIT}
    assert chunks_of(game) == ["00002.lz4", "00003.lz4", "00004.lz4"]


def test_damaged_second_file_of_a_chunk(packed):
    """The first is good and comes back; the chunk stays for the second."""
    game, data, _ = packed
    store = Store(store_dir(game))
    event = store.verified()["00001.lz4"]
    store.append({**event, "piece_hashes": [event["piece_hashes"][0], "0" * 64]})
    with pytest.raises(Damaged):
        restore(game)
    assert set(on_disk(game)) == {QUOTED, "a.pak"}
    assert "00001.lz4" in chunks_of(game)


def test_chunk_that_also_starts_a_later_file_is_kept(fake_game):
    """pack never lays files out like this, but a manifest may say it."""
    small_file, large_file = b"s" * 1000, content(5, 3000)
    game = fake_game({})
    store = Store(store_dir(game))
    pieces = {
        "small": [("00000.lz4", 0, 1000)],
        "large": [("00000.lz4", 1000, 1000), ("00001.lz4", 0, 2000)],
    }
    store.write_manifest(
        {
            "version": 1,
            "appid": game.appid,
            "name": game.name,
            "install_dir": game.install_dir.name,
            "method": "fast",
            "files": [
                {
                    "path": path,
                    "size": sum(length for _, _, length in places),
                    "mode": 0o644,
                    "mtime_ns": OLD,
                    "pieces": [
                        dict(chunk=chunk, offset=offset, length=length, sha256=None)
                        for chunk, offset, length in places
                    ],
                }
                for path, places in pieces.items()
            ],
        }
    )
    for chunk, parts in (
        ("00000.lz4", [small_file, large_file[:1000]]),
        ("00001.lz4", [large_file[1000:]]),
    ):
        size = compress(METHODS["fast"], parts, store.chunk_path(chunk), None)
        hashes = [hashlib.sha256(part).hexdigest() for part in parts]
        store.append(
            {
                "event": "verified",
                "chunk": chunk,
                "piece_hashes": hashes,
                "compressed_size": size,
            }
        )

    assert restore(game, stop_after(1)) is False
    assert on_disk(game) == {"small": small_file}
    assert chunks_of(game) == ["00000.lz4", "00001.lz4"]
    assert restore(game)
    assert on_disk(game) == {"small": small_file, "large": large_file}


def test_missing_file_without_good_chunks_deletes_nothing(small, entries):  # noqa: F811
    game, data = small
    run(game, entries(game), should_stop=stop_after(3))
    (game.install_dir / SPLIT).unlink()
    before, chunks, events = on_disk(game), chunks_of(game), names(game)
    with pytest.raises(Damaged) as caught:
        restore(game)
    assert caught.value.chunk == "00003.lz4"
    assert (on_disk(game), chunks_of(game), names(game)) == (before, chunks, events)


def test_event_with_too_few_hashes_recognises_no_file(packed):
    game, data, _ = packed
    store = Store(store_dir(game))
    event = store.verified()["00001.lz4"]
    store.append({**event, "piece_hashes": event["piece_hashes"][:1]})
    rewrite(game.install_dir / "data/b.pak", data["data/b.pak"], OLD + 99)
    with pytest.raises(Conflict):
        restore(game)


def test_file_that_vanishes_after_the_checks(small, entries, monkeypatch):  # noqa: F811
    """It was not yet there for one check, and gone again after the next."""
    game, data = small
    run(game, entries(game, "a.pak"), should_stop=stop_after(0))
    (game.install_dir / "a.pak").unlink()
    monkeypatch.setattr(unpack_module, "missing_files", lambda *args: [])
    with pytest.raises(Damaged) as caught:
        restore(game)
    assert caught.value.chunk == "00000.lz4"


def test_event_with_too_few_hashes_changes_nothing(packed):
    game, *_ = packed
    store = Store(store_dir(game))
    event = store.verified()["00001.lz4"]
    store.append({**event, "piece_hashes": event["piece_hashes"][:1]})
    events = names(game)
    with pytest.raises(Damaged) as caught:
        restore(game)
    assert caught.value.chunk == "00001.lz4"
    assert names(game) == events
    assert on_disk(game) == {}


# A full drive


@pytest.mark.parametrize("step", ["pwrite", "fsync", "link", "mkdir"])
@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EDQUOT])
def test_full_disk_while_restoring(packed, monkeypatch, step, code):
    game, data, before = packed
    real = getattr(os, step)

    def failing(*args, **kwargs):
        if "00000.lz4" not in chunks_of(game):
            raise OSError(code, "full")
        return real(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, step, failing)
        with pytest.raises(NoSpace):
            restore(game)

    assert set(on_disk(game)) <= {QUOTED, "a.pak"}
    assert chunks_of(game) == [f"0000{number}.lz4" for number in range(1, 5)]
    assert restore(game)
    assert_restored(game, data, before)


@pytest.mark.parametrize("event", ["started", "restored", "dropped", "done"])
def test_full_disk_while_writing_the_journal(packed, monkeypatch, event):
    game, data, before = packed
    real = Store.append

    def failing(store, entry):
        if entry["event"] == event:
            with store_module.full_disk_as_no_space():
                full_disk()
        real(store, entry)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "append", failing)
        with pytest.raises(NoSpace):
            restore(game)
    assert recoverable(game) == data
    assert restore(game)
    assert_restored(game, data, before)


def sizes_of(game):
    return {
        chunk: event["compressed_size"]
        for chunk, event in Store(store_dir(game)).verified().items()
    }


def test_space_needed_for_a_whole_restore(packed):
    game, data, _ = packed
    original = sum(map(len, data.values()))
    compressed = sum(sizes_of(game).values())
    assert space_needed(Store(store_dir(game))) == (
        original - compressed + 512 * MB + GB
    )


def test_space_needed_makes_room_for_a_file_larger_than_a_chunk(
    packed, monkeypatch
):
    game, data, _ = packed
    sizes = sizes_of(game)
    split = sum(sizes[f"0000{number}.lz4"] for number in (2, 3, 4))
    monkeypatch.setattr(unpack_module, "CHUNK_SIZE", split - 1)
    assert space_needed(Store(store_dir(game))) == (
        sum(map(len, data.values())) - sum(sizes.values()) + split + GB
    )


def test_space_needed_counts_only_what_is_left(packed):
    game, data, _ = packed
    sizes = sizes_of(game)
    store = Store(store_dir(game))
    assert restore(game, stop_after(2)) is False
    split = sum(sizes[f"0000{number}.lz4"] for number in (2, 3, 4))
    assert space_needed(store) == len(data[SPLIT]) - split + 512 * MB + GB

    rewrite(game.install_dir / SPLIT, data[SPLIT])
    assert space_needed(store) == 0


def test_space_does_not_count_on_a_chunk_that_is_freed_late(packed):
    """Only a small file is missing from a chunk: it frees more than it takes."""
    game, data, before = packed
    target = game.install_dir / "data/b.pak"
    target.write_bytes(data["data/b.pak"])
    os.utime(target, ns=(1, before["data/b.pak"][1]))
    sizes = sizes_of(game)
    assert len(data["a.pak"]) < sizes["00001.lz4"]
    rest = len(data[QUOTED] + data[SPLIT]) - (
        sum(sizes.values()) - sizes["00001.lz4"]
    )
    assert space_needed(Store(store_dir(game))) == rest + 512 * MB + GB


def test_free_space_is_checked_first(packed, monkeypatch):
    game, data, before = packed
    needed = space_needed(Store(store_dir(game)))
    events = names(game)
    free = needed - 1
    monkeypatch.setattr(shutil, "disk_usage", lambda path: Usage(9 * GB, 0, free))
    with pytest.raises(NoSpace, match=str(needed)):
        restore(game)
    assert (on_disk(game), names(game)) == ({}, events)
    free = needed
    assert restore(game)
    assert_restored(game, data, before)


def test_full_drive_does_not_stop_a_restore_that_writes_nothing(
    packed, monkeypatch
):
    game, data, _ = packed
    for path, body in data.items():
        rewrite(game.install_dir / path, body)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: Usage(9 * GB, 0, 0))
    assert restore(game)
    assert on_disk(game) == data


# Stopping


@pytest.mark.parametrize("chunks", range(5))
def test_stopped_restore_continues(packed, chunks):
    game, data, before = packed
    seen = []

    def watch(done, total):
        seen.append((done, total))

    assert restore(game, stop_after(chunks), watch) is False
    assert not parts_of(game)
    assert recoverable(game) == data
    # A stop inside the big file starts it over, and keeps its chunks.
    assert len(chunks_of(game)) == 5 - min(chunks, 2)
    assert seen == sorted(seen)
    seen.clear()
    assert restore(game, progress=watch) is True
    assert_restored(game, data, before)
    assert seen == sorted(seen) and seen[-1][0] == seen[-1][1]


@pytest.mark.parametrize("chunks", range(5))
def test_stopped_restore_is_undone(packed, chunks):
    game, data, before = packed
    restore(game, stop_after(chunks))
    assert resume(game).completed
    assert on_disk(game) == {}
    assert recoverable(game) == data
    assert restore(game)
    assert_restored(game, data, before)


def test_stop_while_comparing_a_large_file(packed):
    game, data, _ = packed
    rewrite(game.install_dir / SPLIT, data[SPLIT], OLD + 99)
    events = names(game)
    assert restore(game, stop_after(1)) is False
    assert names(game) == events


# Folders and other refusals


def test_folders_that_are_gone_are_made_again(packed):
    game, data, before = packed
    shutil.rmtree(game.install_dir)
    assert restore(game, stop_after(0)) is False
    assert game.install_dir.is_dir()  # or continue_pack would refuse
    game.install_dir.rmdir()
    game.install_dir.parent.rmdir()
    assert restore(game)
    assert_restored(game, data, before)


def test_missing_library_is_left_alone(packed):
    game, *_ = packed
    away = game.library.with_name("card taken out")
    game.library.rename(away)
    with pytest.raises(LibraryMissing):
        restore(game)
    assert not game.library.exists()


@pytest.mark.parametrize("kind", ["symlink", "file"])
def test_folder_replaced_by_something_else_is_a_conflict(packed, tmp_path, kind):
    game, data, _ = packed
    moved = tmp_path / "moved"
    (game.install_dir / "data").rename(moved)
    leftover = part_path(moved / "x")
    leftover.write_bytes(b"theirs")
    if kind == "symlink":
        (game.install_dir / "data").symlink_to(moved)
    else:
        (game.install_dir / "data").write_bytes(b"x")
    chunks = chunks_of(game)
    with pytest.raises(Conflict) as caught:
        restore(game)
    assert sorted(caught.value.paths) == ["data/b.pak", SPLIT]
    assert chunks_of(game) == chunks
    assert leftover.exists() and not (moved / "b.pak").exists()


def test_folder_replaced_during_the_job(packed, tmp_path):
    game, *_ = packed
    moved = tmp_path / "moved"

    def swap(done, total):
        if done == total and not moved.exists():
            (game.install_dir / "data").rename(moved)
            (game.install_dir / "data").symlink_to(moved)

    with pytest.raises(Conflict) as caught:
        restore(game, progress=swap)
    assert caught.value.paths == [SPLIT]
    assert not (moved / "deep/split.pak").exists()
    assert "00002.lz4" in chunks_of(game)


def test_install_folder_that_is_a_symlink_is_refused(packed):
    game, *_ = packed
    game.install_dir.rename(game.library / "aside")
    game.install_dir.symlink_to(game.library / "aside")
    with pytest.raises(UnsafePath):
        restore(game)


def test_busy_missing_store_and_missing_tool(packed, monkeypatch):
    game, *_ = packed
    with Store(store_dir(game)).lock():
        with pytest.raises(Busy):
            restore(game)
    events = names(game)
    with monkeypatch.context() as patch:
        patch.setenv("PATH", "/nonexistent")
        with pytest.raises(ToolMissing):
            restore(game)
    assert names(game) == events
    assert restore(game)
    with pytest.raises(BadStore):
        restore(game)


# Publishing


@pytest.mark.parametrize("code", ["EPERM", "ENOTSUP", "EOPNOTSUPP", "ENOSYS", "EMLINK"])
def test_drive_without_hard_links(packed, monkeypatch, code):
    game, data, before = packed

    def no_links(*args, **kwargs):
        raise OSError(getattr(errno, code), "no links")

    monkeypatch.setattr(os, "link", no_links)
    assert restore(game)
    assert_restored(game, data, before)


def test_drive_without_hard_links_still_replaces_nothing(packed, monkeypatch):
    game, *_ = packed

    def no_links(part, target):
        target.write_bytes(b"from Steam")
        raise OSError(errno.EPERM, "no links")

    monkeypatch.setattr(os, "link", no_links)
    with pytest.raises(Conflict) as caught:
        restore(game)
    assert caught.value.paths == [QUOTED]
    assert on_disk(game) == {QUOTED: b"from Steam"}
    assert len(chunks_of(game)) == 5


def test_other_errors_of_link_are_not_hidden(packed, monkeypatch):
    game, *_ = packed

    def broken(*args):
        raise OSError(errno.EIO, "broken drive")

    monkeypatch.setattr(os, "link", broken)
    with pytest.raises(OSError, match="broken drive"):
        restore(game)
    assert on_disk(game) == {}


@pytest.mark.parametrize("finish", [restore, resume])
def test_killed_between_link_and_unlink(packed, monkeypatch, finish):
    game, data, before = packed
    real = os.unlink

    def die(path, **kwargs):
        if PART_NAME.fullmatch(os.path.basename(path)):
            raise Killed
        real(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", die)
        with pytest.raises(Killed):
            restore(game)
    assert os.stat(game.install_dir / QUOTED).st_nlink == 2
    assert finish(game)
    if finish is resume:
        assert on_disk(game) == {}
        assert recoverable(game) == data
        assert restore(game)
    assert_restored(game, data, before)


# Interruptions

RESTORE_STEPS = (*STEPS, "link", "rename", "rmdir", "fchmod", "utime", "pwrite")


def assert_nothing_lost(game, data, moment):
    for path in parts_of(game):
        assert path.stat().st_nlink <= 2
    found = {
        path: body
        for path, body in recoverable(game).items()
        if not PART_NAME.fullmatch(os.path.basename(path))
    }
    assert found == data, moment
    # What a chunk held is only gone once the file is there in full.
    if (store_dir(game) / "manifest.json").exists():
        store = Store(store_dir(game))
        verified = store.verified()
        there = on_disk(game)
        for chunk, pieces in chunk_pieces(store.read_manifest()).items():
            if not store.is_good(chunk, verified):
                for piece in pieces:
                    assert there[piece.file["path"]] == data[piece.file["path"]]


@pytest.mark.parametrize("state", ["packed", "folder gone", "touched files"])
@pytest.mark.parametrize("finish", [restore, resume])
def test_killed_at_any_step_loses_nothing_and_can_finish(
    packed, monkeypatch, tmp_path, state, finish
):
    game, data, before = packed
    steamapps = game.library / "steamapps"
    if state == "folder gone":
        shutil.rmtree(game.install_dir)
    elif state == "touched files":
        for path in ("a.pak", SPLIT):
            rewrite(game.install_dir / path, data[path], OLD + 99)
    shutil.copytree(steamapps, tmp_path / "start")
    moment = 0
    while True:
        with monkeypatch.context() as patch:
            kill_at(patch, moment, RESTORE_STEPS)
            try:
                restore(game)
                break
            except Killed:
                pass
        assert_nothing_lost(game, data, moment)

        # Killed again while going on, at a different step each time.
        with monkeypatch.context() as patch:
            kill_at(patch, moment % 29, RESTORE_STEPS)
            try:
                finish(game)
            except (Killed, BadStore):
                pass
            except InstallFolderMissing:  # as before the restore began
                assert state == "folder gone" and finish is resume
            except SourceChanged:  # as before the restore began
                assert state == "touched files" and finish is resume
        assert_nothing_lost(game, data, moment)

        if (store_dir(game) / "manifest.json").exists():
            can_pack = game.install_dir.exists() and not any(
                mtime == (OLD + 99) * 10**9
                for _, mtime, _ in attributes(game).values()
            )
            if finish is resume and can_pack:
                assert resume(game).completed
                assert on_disk(game) == {}
                assert_nothing_lost(game, data, moment)
            assert restore(game)
        else:
            with pytest.raises(BadStore):  # done, and this clears the trash
                restore(game)
        assert_restored(game, data, before)

        shutil.rmtree(steamapps)
        shutil.copytree(tmp_path / "start", steamapps)
        moment += 1
    assert moment > 60
    assert_restored(game, data, before)


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS refuses such names")
def test_file_name_that_is_not_utf8(fake_game, entries):
    name = os.fsdecode(b"caf\xe9\xff.pak")
    game = fake_game({name: (b"x" * 1000, OLD)})
    run(game, entries(game))
    assert restore(game)
    assert on_disk(game) == {name: b"x" * 1000}

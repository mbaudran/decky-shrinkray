import errno
import hashlib
import os
import shutil
import stat
import sys
import zlib
from contextlib import suppress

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

from shrinkray_engine import control
from shrinkray_engine import pack as pack_module
from shrinkray_engine import space as space_module
from shrinkray_engine import store as store_module
from shrinkray_engine import unpack as unpack_module
from shrinkray_engine.manifest import chunk_pieces
from shrinkray_engine.methods import METHODS, compress
from shrinkray_engine.model import (
    BadStore,
    Busy,
    Conflict,
    Damaged,
    FileEntry,
    DriveError,
    InstallFolderMissing,
    LibraryMissing,
    NoSpace,
    SourceChanged,
    ToolMissing,
    UnsafePath,
)
from shrinkray_engine.pack import continue_pack
from shrinkray_engine.paths import PART_NAME, part_path
from shrinkray_engine.space import expected_space, space_needed
from shrinkray_engine.store import Store, store_dir
from shrinkray_engine.unpack import unpack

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


FOREIGN = b"a newer version from Steam"


def make_uncovered(game):
    """Have a changed file whose original can no longer be given back."""
    store = Store(store_dir(game))
    store.append({"event": "dropped", "chunk": "00003.lz4"})
    store.chunk_path("00003.lz4").unlink()
    rewrite(game.install_dir / SPLIT, FOREIGN, OLD + 5)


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

    assert seen[before:] == [
        {"event": "started", "job": "unpack"},
        dropped(0),
        dropped(1),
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
        "fsync journal",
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


def test_content_is_on_disk_before_a_file_gets_the_originals_time(
    packed, monkeypatch
):
    """Or a power cut could leave a file that looks right and holds nothing."""
    game, data, _ = packed
    target = game.install_dir / SPLIT
    rewrite(target, data[SPLIT], OLD + 99)
    target.chmod(0o600)
    inode = target.stat().st_ino
    log = []

    def record(name):
        real = getattr(os, name)

        def wrapper(fd, *args, **kwargs):
            real(fd, *args, **kwargs)
            if isinstance(fd, int) and os.fstat(fd).st_ino == inode:
                log.append(name)

        monkeypatch.setattr(os, name, wrapper)

    for name in ("fsync", "fchmod", "utime"):
        record(name)
    assert restore(game)
    assert log == ["fsync", "fchmod", "utime", "fsync"]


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
    real = os.link

    def meddle(part, published):
        real(part, published)
        if published.name == "b.pak":
            target.unlink()
            if change == "replaced":
                target.write_bytes(b"new")

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", meddle)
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
    with pytest.raises(DriveError):
        run(game, entries(game))
    synced = []
    monkeypatch.setattr(os, "sync", lambda: synced.append(1))
    assert restore(game)
    assert synced
    target.chmod(0o644)
    assert on_disk(game) == data


# Files that only look like the original


def alter(path, offset=0):
    """Change one byte of a file, and nothing that a look at it would show."""
    info = os.stat(path)
    path.chmod(0o600)
    with open(path, "r+b") as file:
        file.seek(offset)
        byte = file.read(1)[0]
        file.seek(offset)
        file.write(bytes([byte ^ 255]))
    path.chmod(stat.S_IMODE(info.st_mode))
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))


def kill_before_deleting(game, listed, monkeypatch, name):
    real = os.unlink

    def die(path, **kwargs):
        if os.path.basename(path) == name:
            raise Killed
        real(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", die)
        with pytest.raises(Killed):
            run(game, listed)


def test_altered_file_does_not_cost_the_good_chunk(
    small, entries, monkeypatch  # noqa: F811
):
    """Killed between verifying and deleting, so both copies are there."""
    game, data = small
    before = attributes(game)
    kill_before_deleting(game, entries(game), monkeypatch, "a.pak")
    target = game.install_dir / "a.pak"
    alter(target, 5000)
    altered = target.read_bytes()
    with pytest.raises(SourceChanged, match="a.pak"):
        resume(game)
    chunks = chunks_of(game)
    kept = []
    for _ in range(2):
        with pytest.raises(Conflict) as caught:
            unpack(game, None, quiet, never, kept.append)
        assert caught.value.paths == ["a.pak"]
    assert kept == []
    assert target.read_bytes() == altered
    assert chunks_of(game) == chunks

    target.unlink()
    assert restore(game)
    assert_restored(game, data, before)


@pytest.mark.parametrize("piece", [0, 1])
@pytest.mark.parametrize("dropped", [False, True])
def test_altered_file_that_chunks_hold_in_part_is_kept(
    small, entries, piece, dropped  # noqa: F811
):
    """Its pieces 0 and 1 are known. The chunk of 0 may be gone already."""
    game, data = small
    run(game, entries(game, SPLIT), should_stop=stop_after(2))
    if dropped:
        store = Store(store_dir(game))
        store.append({"event": "dropped", "chunk": "00000.lz4"})
        store.chunk_path("00000.lz4").unlink()
    target = game.install_dir / SPLIT
    alter(target, piece * 64 * KB)
    altered = target.read_bytes()
    before = attributes_and_inode(target)
    kept = []
    assert unpack(game, None, quiet, never, kept.append)
    assert kept == [SPLIT]
    assert attributes_and_inode(target) == before
    assert on_disk(game) == {**data, SPLIT: altered}


def test_only_files_with_a_piece_in_a_good_chunk_are_hashed(
    small, entries, monkeypatch  # noqa: F811
):
    game, data = small
    listed = entries(game)
    kill_before_deleting(game, listed, monkeypatch, "a.pak")
    real = unpack_module._Unpacker._hash_piece
    hashed = []

    def noting(unpacker, source, piece):
        hashed.append(piece.file["path"])
        return real(unpacker, source, piece)

    monkeypatch.setattr(unpack_module._Unpacker, "_hash_piece", noting)
    assert restore(game)
    assert hashed == ["a.pak", "data/b.pak"]
    assert on_disk(game) == data


def test_file_that_cannot_be_compared_with_its_good_chunk(packed):
    game, data, before = packed
    target = game.install_dir / "a.pak"
    rewrite(target, data["a.pak"])
    os.utime(target, ns=(1, before["a.pak"][1]))
    target.chmod(0)
    with pytest.raises(Conflict):
        restore(game)
    assert len(chunks_of(game)) == 5
    target.chmod(0o600)
    assert restore(game)
    assert_restored(game, data, before)


def test_kept_file_that_looks_like_the_original_leaves_a_way_out(packed):
    game, data, before = packed
    make_uncovered(game)
    target = game.install_dir / SPLIT
    rewrite(target, data[SPLIT])
    os.utime(target, ns=(1, before[SPLIT][1]))
    alter(target)
    altered = target.read_bytes()
    assert restore(game, stop_after(1)) is False
    with pytest.raises(SourceChanged, match=SPLIT):
        resume(game)
    kept = []
    assert unpack(game, None, quiet, never, kept.append)
    assert kept == [SPLIT]
    assert on_disk(game) == {**data, SPLIT: altered}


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


def attributes_and_inode(path):
    info = os.lstat(path)
    return info.st_ino, info.st_mode, info.st_mtime_ns, info.st_size


@pytest.mark.parametrize("chunks", [0, 1, 2])
def test_changed_file_that_was_never_fully_packed_is_kept(
    small, entries, chunks  # noqa: F811
):
    """A Steam update came during a pack: the file there is the only copy."""
    game, data = small
    run(game, entries(game), should_stop=stop_after(2 + chunks))
    target = game.install_dir / SPLIT
    rewrite(target, b"updated by Steam", OLD + 1)
    target.chmod(0o600)
    before = attributes_and_inode(target)
    seen = []
    kept = []

    assert unpack(game, None, lambda *step: seen.append(step), never, kept.append)

    assert kept == [SPLIT]
    assert attributes_and_inode(target) == before
    assert on_disk(game) == {**data, SPLIT: b"updated by Steam"}
    assert not store_dir(game).exists()
    assert seen == sorted(seen) and seen[-1][0] == seen[-1][1]


def test_kept_is_journaled_and_stays_kept(packed, monkeypatch):
    game, data, _ = packed
    make_uncovered(game)
    for _ in range(2):
        kept = []
        assert unpack(game, None, quiet, stop_after(0), kept.append) is False
        assert kept == [SPLIT]
        assert Store(store_dir(game)).events()[-1] == {"event": "kept", "path": SPLIT}
    assert restore(game)  # on_kept can be left out
    assert on_disk(game) == {**data, SPLIT: FOREIGN}


def test_link_in_place_of_a_file_that_was_never_packed_is_kept(
    small, entries, tmp_path  # noqa: F811
):
    game, data = small
    run(game, entries(game), should_stop=stop_after(0))
    (game.install_dir / "a.pak").rename(tmp_path / "moved")
    (game.install_dir / "a.pak").symlink_to(tmp_path / "moved")
    assert restore(game)
    assert (game.install_dir / "a.pak").is_symlink()
    assert on_disk(game) == data


def test_file_changed_after_it_came_back_is_kept(packed):
    game, data, _ = packed
    assert restore(game, stop_after(1)) is False
    rewrite(game.install_dir / QUOTED, b"a new version")
    assert restore(game)
    assert on_disk(game) == {**data, QUOTED: b"a new version"}


def test_kept_file_is_never_deleted_by_a_pack(packed):
    game, *_ = packed
    make_uncovered(game)
    target = game.install_dir / SPLIT
    before = attributes_and_inode(target)
    assert restore(game, stop_after(0)) is False
    chunks = chunks_of(game)
    with pytest.raises(SourceChanged, match=SPLIT):
        resume(game)
    assert attributes_and_inode(target) == before
    assert chunks_of(game) == chunks


def test_a_conflict_that_appears_during_the_job_never_becomes_kept(packed):
    game, *_ = packed
    target = game.install_dir / SPLIT

    def reinstall(done, total):
        if done == total:
            rewrite(target, FOREIGN)

    for progress in (reinstall, quiet, quiet):
        with pytest.raises(Conflict) as caught:
            restore(game, progress=progress)
        assert caught.value.paths == [SPLIT]
        assert target.read_bytes() == FOREIGN
        assert chunks_of(game) == ["00002.lz4", "00003.lz4", "00004.lz4"]


def test_kept_file_that_changes_during_the_job(packed):
    game, *_ = packed
    make_uncovered(game)

    def change(done, total):
        rewrite(game.install_dir / SPLIT, b"again")

    with pytest.raises(SourceChanged, match=SPLIT):
        restore(game, progress=change)
    assert restore(game)
    assert on_disk(game)[SPLIT] == b"again"


# Damage


def flip(path):
    good = path.read_bytes()
    middle = len(good) // 4
    path.write_bytes(good[:middle] + bytes([good[middle] ^ 255]) + good[middle + 1 :])


@pytest.mark.parametrize("damage", ["flipped", "cut", "gone", "another", "tool"])
@pytest.mark.parametrize(
    "chunk, lost",
    [
        ("00000.lz4", [QUOTED]),
        ("00001.lz4", ["a.pak", "data/b.pak"]),
        ("00002.lz4", [SPLIT]),
        ("00003.lz4", [SPLIT]),
    ],
)
def test_damaged_chunk_does_not_stop_the_others(
    packed, monkeypatch, damage, chunk, lost
):
    game, data, before = packed
    store = Store(store_dir(game))
    path = store.chunk_path(chunk)
    if damage == "flipped":
        flip(path)
    elif damage == "cut":
        path.write_bytes(path.read_bytes()[:-20])
    elif damage == "gone":
        path.unlink()
    elif damage == "another":
        event = store.verified()[chunk]
        wrong = ["0" * 64] * len(event["piece_hashes"])
        good_event = event
        store.append({**event, "piece_hashes": wrong})

    def failing(method, src, bin_dir):
        if src.name == chunk:
            yield b"some"
            raise store_module.ToolFailed("exit 1")
        yield from real(method, src, bin_dir)

    real = store_module.decompress
    holding = {
        chunk
        for chunk, pieces in chunk_pieces(store.read_manifest()).items()
        if any(piece.file["path"] in lost for piece in pieces)
    }
    expected = sorted(holding & set(chunks_of(game)))
    with monkeypatch.context() as patch:
        if damage == "tool":
            patch.setattr(store_module, "decompress", failing)
        with pytest.raises(Damaged) as caught:
            restore(game)

    assert caught.value.chunk == chunk
    assert caught.value.chunks == [chunk]
    assert caught.value.files == lost
    there = {path: body for path, body in data.items() if path not in lost}
    assert on_disk(game) == there
    assert chunks_of(game) == expected
    assert "done" not in names(game)[-1:]

    # Steam's verify brings the rest back, with the time of the download.
    if damage == "another":
        store.append(good_event)
    for path in lost:
        rewrite(game.install_dir / path, data[path], OLD + 99)
    assert restore(game)
    assert_restored(game, data, before)


def test_a_lost_big_file_takes_no_more_space(small, entries):  # noqa: F811
    """a.pak shares the last chunk of the big file, whose middle is damaged."""
    game, data = small
    run(game, entries(game, SPLIT, "a.pak"))
    assert len(chunks_of(game)) == 3
    flip(Store(store_dir(game)).chunk_path("00001.lz4"))
    parts = []
    with pytest.raises(Damaged) as caught:
        restore(game, progress=lambda *step: parts.append(len(parts_of(game))))
    assert caught.value.files == [SPLIT]
    assert max(parts) == 1
    assert on_disk(game) == {p: b for p, b in data.items() if p != SPLIT}
    assert len(chunks_of(game)) == 3


def test_all_damage_is_reported_at_once(packed):
    game, data, _ = packed
    store = Store(store_dir(game))
    flip(store.chunk_path("00000.lz4"))
    store.chunk_path("00003.lz4").unlink()
    with pytest.raises(Damaged) as caught:
        restore(game)
    assert caught.value.chunk == "00000.lz4"
    assert caught.value.chunks == ["00000.lz4", "00003.lz4"]
    assert caught.value.files == [QUOTED, SPLIT]
    assert set(on_disk(game)) == {"a.pak", "data/b.pak"}
    assert chunks_of(game) == ["00000.lz4", "00002.lz4", "00004.lz4"]


def test_damage_to_a_file_that_is_there_does_not_matter(packed):
    game, data, before = packed
    for path in ("data/b.pak", SPLIT):
        rewrite(game.install_dir / path, data[path])
        os.utime(game.install_dir / path, ns=(1, before[path][1]))
    store = Store(store_dir(game))
    chunk = store.chunk_path("00001.lz4")
    parts = [data["a.pak"], b"B" * len(data["data/b.pak"])]
    size = compress(METHODS["fast"], parts, chunk, None)
    store.append({**store.verified()["00001.lz4"], "compressed_size": size})
    flip(store.chunk_path("00003.lz4"))
    assert restore(game)
    assert_restored(game, data, before)


def test_card_taken_out_during_the_job_is_not_damage(packed):
    game, data, before = packed
    away = game.library.with_name("card taken out")

    def take_out():
        if chunks_of(game) and "00000.lz4" not in chunks_of(game):
            game.library.rename(away)
        return False

    with pytest.raises(LibraryMissing):
        restore(game, take_out)
    away.rename(game.library)
    assert restore(game)
    assert_restored(game, data, before)


@pytest.mark.parametrize("moment", ["between chunks", "while reading"])
def test_card_taken_out_while_packing_again_is_not_damage(packed, moment):
    game, data, before = packed
    assert restore(game, stop_after(4)) is False
    away = game.library.with_name("card taken out")

    def take_out(*progress):
        if game.library.exists():
            game.library.rename(away)
        return False

    stop, progress = (take_out, quiet)
    if moment == "while reading":
        stop, progress = (never, take_out)
    with pytest.raises(LibraryMissing):
        continue_pack(game, None, progress, stop)
    assert not game.library.exists()
    away.rename(game.library)
    assert resume(game).completed
    assert restore(game)
    assert_restored(game, data, before)


def test_library_is_looked_for_before_reporting_damage(packed, monkeypatch):
    game, *_ = packed
    flip(Store(store_dir(game)).chunk_path("00002.lz4"))
    away = game.library.with_name("card taken out")

    def failing(store, *args):
        game.library.rename(away)
        raise Damaged("00000.lz4")
        yield

    monkeypatch.setattr(Store, "read_chunk", failing)
    with pytest.raises(LibraryMissing):
        restore(game)


def test_damage_in_the_last_piece_publishes_nothing(packed):
    game, data, _ = packed
    store = Store(store_dir(game))
    event = store.verified()["00004.lz4"]
    store.append({**event, "piece_hashes": ["0" * 64]})
    with pytest.raises(Damaged) as caught:
        restore(game)
    assert caught.value.chunk == "00004.lz4"
    assert not parts_of(game)
    assert set(on_disk(game)) == set(data) - {SPLIT}
    assert chunks_of(game) == ["00002.lz4", "00003.lz4", "00004.lz4"]


def test_damaged_second_file_of_a_chunk(packed):
    """The first is good and comes back; the chunk stays for the second."""
    game, data, _ = packed
    store = Store(store_dir(game))
    event = store.verified()["00001.lz4"]
    store.append({**event, "piece_hashes": [event["piece_hashes"][0], "0" * 64]})
    with pytest.raises(Damaged) as caught:
        restore(game)
    assert caught.value.files == ["data/b.pak"]
    assert set(on_disk(game)) == {QUOTED, "a.pak", SPLIT}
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
            "id": "a" * 32,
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
                        dict(chunk=chunk, offset=offset, length=length)
                        for chunk, offset, length in places
                    ],
                }
                for path, places in pieces.items()
            ],
        }
    )
    store.append({"event": "started", "job": "pack"})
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
    store.append({"event": "done", "job": "pack"})

    second = store.chunk_path("00001.lz4")
    second.rename(game.library / "aside")
    # Only the small file can be restored, and that frees nothing.
    assert space_needed(store) == len(small_file) + 512 * MB + GB
    (game.library / "aside").rename(second)

    assert restore(game, stop_after(1)) is False
    assert on_disk(game) == {"small": small_file}
    assert chunks_of(game) == ["00000.lz4", "00001.lz4"]
    assert restore(game)
    assert on_disk(game) == {"small": small_file, "large": large_file}


def test_missing_file_without_good_chunks_does_not_stop_the_others(
    small, entries  # noqa: F811
):
    game, data = small
    run(game, entries(game), should_stop=stop_after(3))
    (game.install_dir / SPLIT).unlink()
    for _ in range(2):
        with pytest.raises(Damaged) as caught:
            restore(game)
        assert caught.value.chunks == ["00003.lz4", "00004.lz4"]
        assert caught.value.files == [SPLIT]
        assert on_disk(game) == {p: b for p, b in data.items() if p != SPLIT}
        assert chunks_of(game) == ["00002.lz4"]
    # Its last chunks were never made, so its content cannot be recognised.
    rewrite(game.install_dir / SPLIT, data[SPLIT], OLD + 99)
    assert restore(game)
    assert on_disk(game) == data


def test_event_with_too_few_hashes_recognises_no_file(packed):
    game, data, _ = packed
    store = Store(store_dir(game))
    event = store.verified()["00001.lz4"]
    store.append({**event, "piece_hashes": event["piece_hashes"][:1]})
    rewrite(game.install_dir / "data/b.pak", data["data/b.pak"], OLD + 99)
    with pytest.raises(Conflict):
        restore(game)


def test_event_with_too_few_hashes_vouches_for_nothing(packed):
    game, data, _ = packed
    store = Store(store_dir(game))
    event = store.verified()["00001.lz4"]
    store.append({**event, "piece_hashes": event["piece_hashes"][:1]})
    sizes = sizes_of(game)
    del sizes["00001.lz4"]
    growth = len(data[QUOTED] + data[SPLIT]) - sum(sizes.values())
    assert space_needed(store) == growth + 512 * MB + GB
    with pytest.raises(Damaged) as caught:
        restore(game)
    assert caught.value.chunks == ["00001.lz4"]
    assert set(on_disk(game)) == {QUOTED, SPLIT}


# Packing again on top of a damaged chunk


def bring_back(game, data, before, *paths):
    """Put files back as an unpack leaves them once it has accepted them."""
    for path in paths:
        target = game.install_dir / path
        rewrite(target, data[path])
        os.chmod(target, before[path][0])
        os.utime(target, ns=(1, before[path][1]))


def once_accepted(game, path):
    """A should_stop for when a file has the original's time again."""
    return lambda: (game.install_dir / path).stat().st_mtime < OLD + 99


def assert_safe(game, data):
    """Every file is there, or its chunks really decode to it."""
    there = on_disk(game)
    store = Store(store_dir(game))
    verified = store.verified()
    chunks = chunk_pieces(store.read_manifest())
    for path, body in data.items():
        if path in there:
            assert there[path] == body
            continue
        for chunk, pieces in chunks.items():
            if any(piece.file["path"] == path for piece in pieces):
                for _ in store.read_chunk(
                    chunk,
                    [piece.length for piece in pieces],
                    verified[chunk]["piece_hashes"],
                    METHODS["fast"],
                    None,
                ):
                    pass


def test_damaged_chunk_is_made_again_before_its_files_are_deleted(packed):
    game, data, before = packed
    flip(Store(store_dir(game)).chunk_path("00001.lz4"))
    with pytest.raises(Damaged):
        restore(game)
    for path in ("a.pak", "data/b.pak"):  # Steam's verify
        rewrite(game.install_dir / path, data[path], OLD + 99)
    assert restore(game, once_accepted(game, "data/b.pak")) is False
    assert on_disk(game) == data

    assert resume(game).completed

    assert on_disk(game) == {}
    assert_safe(game, data)
    assert restore(game)
    assert_restored(game, data, before)


def test_nothing_is_deleted_on_the_strength_of_a_damaged_chunk(packed):
    """b.pak is only in the chunk, so it can't be made again."""
    game, data, before = packed
    chunk = Store(store_dir(game)).chunk_path("00001.lz4")
    flip(chunk)
    bring_back(game, data, before, "a.pak", SPLIT)
    damaged = chunk.read_bytes()
    with pytest.raises(Damaged) as caught:
        resume(game)
    assert caught.value.chunk == "00001.lz4"
    assert on_disk(game) == {path: data[path] for path in ("a.pak", SPLIT)}
    assert chunk.read_bytes() == damaged
    assert "dropped" not in names(game)


@pytest.mark.parametrize("back", [["a.pak"], ["a.pak", "data/b.pak"]])
def test_passing_read_error_while_packing_again(packed, monkeypatch, back):
    game, data, before = packed
    bring_back(game, data, before, *back)
    real = store_module.decompress
    failures = [1]

    def failing_once(method, src, bin_dir):
        if src.name == "00001.lz4" and failures:
            failures.pop()
            raise store_module.ToolFailed("bad read")
        yield from real(method, src, bin_dir)

    monkeypatch.setattr(store_module, "decompress", failing_once)
    if len(back) == 1:
        with pytest.raises(Damaged):
            resume(game)
        assert "dropped" not in names(game)
        assert_safe(game, data)
    assert resume(game).completed
    assert not failures
    assert on_disk(game) == {}
    assert_safe(game, data)


def test_damaged_part_of_a_big_file_is_made_again(packed):
    game, data, before = packed
    flip(Store(store_dir(game)).chunk_path("00003.lz4"))
    bring_back(game, data, before, SPLIT)
    steps = []
    result = continue_pack(game, None, lambda *step: steps.append(step), never)
    assert result.completed
    assert steps == sorted(steps) and steps[-1][0] == steps[-1][1]
    events = Store(store_dir(game)).events()
    dropped = [event["chunk"] for event in events if event["event"] == "dropped"]
    assert dropped == ["00003.lz4"]
    assert_safe(game, data)
    assert restore(game)
    assert_restored(game, data, before)


def test_originals_are_on_disk_before_their_chunk_is_dropped(packed, monkeypatch):
    game, data, before = packed
    flip(Store(store_dir(game)).chunk_path("00001.lz4"))
    bring_back(game, data, before, "a.pak", "data/b.pak")
    data_folder = game.install_dir / "data"
    needed = {
        path.stat().st_ino: path.name
        for path in (
            game.install_dir / "a.pak",
            data_folder / "b.pak",
            data_folder,
            game.install_dir,
            game.install_dir.parent,
        )
    }
    real_fsync, real_append = os.fsync, Store.append
    left = []

    def note_fsync(fd):
        real_fsync(fd)
        needed.pop(os.fstat(fd).st_ino, None)

    def note_append(store, event):
        if event["event"] == "dropped":
            left.append(dict(needed))
        real_append(store, event)

    monkeypatch.setattr(os, "fsync", note_fsync)
    monkeypatch.setattr(Store, "append", note_append)
    assert resume(game).completed
    assert left == [{}]


def test_making_a_chunk_again_never_turns_a_conflict_into_kept(packed):
    game, data, before = packed
    flip(Store(store_dir(game)).chunk_path("00001.lz4"))
    bring_back(game, data, before, "a.pak")
    rewrite(game.install_dir / "data/b.pak", FOREIGN)
    events = names(game)
    with pytest.raises(SourceChanged):
        resume(game)
    assert names(game) == events
    with pytest.raises(Conflict) as caught:
        restore(game)
    assert caught.value.paths == ["data/b.pak"]


def test_file_swapped_before_a_chunk_is_made_again(packed, monkeypatch):
    """Same size and time. The old chunk may be good, and the only true copy."""
    game, data, before = packed
    bring_back(game, data, before, "a.pak", "data/b.pak")
    fake = {**data, "a.pak": b"B" * len(data["a.pak"])}
    real = store_module.decompress

    def failing(method, src, bin_dir):
        if src.name == "00001.lz4":
            bring_back(game, fake, before, "a.pak")
            raise store_module.ToolFailed("bad read")
        yield from real(method, src, bin_dir)

    with monkeypatch.context() as patch:
        patch.setattr(store_module, "decompress", failing)
        with pytest.raises(SourceChanged, match="a.pak"):
            resume(game)
    assert "dropped" not in names(game)
    (game.install_dir / "a.pak").unlink()
    assert restore(game)
    assert_restored(game, data, before)


def test_conflict_that_appears_while_a_chunk_is_checked_again(packed, monkeypatch):
    game, data, before = packed
    flip(Store(store_dir(game)).chunk_path("00001.lz4"))
    bring_back(game, data, before, "a.pak", "data/b.pak")
    target = game.install_dir / "data/b.pak"
    real = store_module.decompress

    def replaced_meanwhile(method, src, bin_dir):
        if src.name == "00001.lz4":
            rewrite(target, FOREIGN)
        yield from real(method, src, bin_dir)

    with monkeypatch.context() as patch:
        patch.setattr(store_module, "decompress", replaced_meanwhile)
        with pytest.raises(SourceChanged):
            resume(game)
    assert "dropped" not in names(game)
    with pytest.raises(Conflict):
        restore(game)
    assert target.read_bytes() == FOREIGN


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


@pytest.mark.parametrize("event", ["started", "dropped", "done"])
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


def test_the_space_to_expect_is_what_a_restore_then_needs(fake_game, entries):
    game = fake_game({"a.pak": (content(1, MB), OLD), "b.pak": (b"\0" * MB, OLD)})
    files = entries(game)
    result = run(game, files, chunk_size=512 * MB)
    ratio = result.compressed_bytes / result.original_bytes
    needed = space_needed(Store(store_dir(game)))
    assert abs(expected_space(game, files, ratio) - needed) <= 1
    assert expected_space(game, [], 0.5) == 0


def test_the_space_to_expect_for_a_file_larger_than_a_chunk(fake_game):
    """All of its chunks have to stay until it is back."""
    file = FileEntry("big.pak", 4 * GB, 0o644, 0)
    assert expected_space(fake_game({}), [file], 0.5) == 2 * GB + 2 * GB + GB


def test_space_needed_makes_room_for_a_file_larger_than_a_chunk(
    packed, monkeypatch
):
    game, data, _ = packed
    sizes = sizes_of(game)
    split = sum(sizes[f"0000{number}.lz4"] for number in (2, 3, 4))
    monkeypatch.setattr(space_module, "CHUNK_SIZE", split - 1)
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


def test_space_does_not_count_on_chunks_that_must_stay(packed):
    """A big file can't come back, so its other chunks are not freed."""
    game, data, _ = packed
    sizes = sizes_of(game)
    store = Store(store_dir(game))
    store.chunk_path("00003.lz4").unlink()
    small_ones = sum(len(data[path]) for path in (QUOTED, "a.pak", "data/b.pak"))
    freed = sizes["00000.lz4"] + sizes["00001.lz4"]
    assert space_needed(store) == small_ones - freed + 512 * MB + GB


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


def test_store_is_not_removed_while_a_file_is_waiting(packed, monkeypatch):
    """Only a mistake in the engine could do that. It must cost nothing."""
    game, data, _ = packed
    with monkeypatch.context() as patch:
        patch.setattr(
            unpack_module._Unpacker, "_finish_piece", lambda unpacker, piece: None
        )
        with pytest.raises(Damaged) as caught:
            restore(game)
    assert sorted(caught.value.files) == sorted(data)
    assert len(chunks_of(game)) == 5
    assert restore(game)
    assert on_disk(game) == data


def test_stop_while_comparing_a_large_file(packed, monkeypatch):
    game, data, _ = packed
    monkeypatch.setattr(control, "ASK_EVERY", 64 * KB)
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


def test_folder_made_by_someone_else_is_flushed_too(packed, monkeypatch):
    """Steam may make a folder at the same moment, and not flush it."""
    game, *_ = packed
    shutil.rmtree(game.install_dir)
    parents = {}
    flushed = []
    real_mkdir, real_fsync = os.mkdir, os.fsync

    def beaten_to_it(path, *args):
        real_mkdir(path, *args)
        parents[os.fspath(path)] = os.stat(os.path.dirname(path)).st_ino
        flushed.clear()
        raise FileExistsError(errno.EEXIST, "exists")

    def note(fd):
        real_fsync(fd)
        flushed.append(os.fstat(fd).st_ino)

    def note_link(part, target, _real=os.link):
        inode = parents.get(os.path.dirname(target))
        assert inode is None or inode in flushed
        _real(part, target)

    monkeypatch.setattr(os, "mkdir", beaten_to_it)
    monkeypatch.setattr(os, "fsync", note)
    monkeypatch.setattr(os, "link", note_link)
    assert restore(game)
    assert len(parents) == 3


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
    with pytest.raises(DriveError, match="broken drive"):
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


@pytest.fixture
def quick_tools(monkeypatch):
    """Compress without starting programs, which are no steps to be killed at."""

    def compress_here(method, pieces, dest, bin_dir, on_wait):
        with open(dest, "wb") as out:
            out.write(zlib.compress(b"".join(map(bytes, pieces)), 1))
            out.flush()
            os.fsync(out.fileno())
            return out.tell()

    def decompress_here(method, src, bin_dir):
        try:
            yield zlib.decompress(src.read_bytes())
        except zlib.error as error:
            raise store_module.ToolFailed(str(error)) from error

    monkeypatch.setattr(pack_module, "compress", compress_here)
    monkeypatch.setattr(store_module, "decompress", decompress_here)


def every_moment(game, monkeypatch, start, job, finished=()):
    """Kill a job at each step in turn, always from the same start."""
    steamapps = game.library / "steamapps"
    shutil.copytree(steamapps, start, symlinks=True)
    for moment in range(sys.maxsize):
        killed = False
        with monkeypatch.context() as patch:
            kill_at(patch, moment, RESTORE_STEPS)
            try:
                job()
            except Killed:
                killed = True
            except finished:
                pass
        yield moment, killed
        if not killed:
            return
        shutil.rmtree(steamapps)
        shutil.copytree(start, steamapps, symlinks=True)


def test_killed_with_a_kept_file(quick_tools, packed, monkeypatch, tmp_path):
    game, data, _ = packed
    make_uncovered(game)
    target = game.install_dir / SPLIT
    others = {path: body for path, body in data.items() if path != SPLIT}
    kept = []

    def job():
        return unpack(game, None, quiet, never, kept.append)

    for moment, killed in every_moment(game, monkeypatch, tmp_path / "start", job):
        assert target.read_bytes() == FOREIGN, moment
        if not killed:
            break
        if moment % 2 and (store_dir(game) / "manifest.json").exists():
            with pytest.raises(SourceChanged):
                resume(game)
        with monkeypatch.context() as patch:
            kill_at(patch, moment % 29, RESTORE_STEPS)
            with suppress(Killed, BadStore):
                job()
        kept.clear()
        if (store_dir(game) / "manifest.json").exists():
            assert job()
            assert kept == [SPLIT], moment
        assert on_disk(game) == {**others, SPLIT: FOREIGN}, moment
        assert target.stat().st_mtime == OLD + 5
    assert moment > 60


@pytest.mark.parametrize("finish", [restore, resume])
def test_killed_with_a_damaged_chunk(
    quick_tools, packed, monkeypatch, tmp_path, finish
):
    game, data, before = packed
    flip(Store(store_dir(game)).chunk_path("00001.lz4"))
    lost = ["a.pak", "data/b.pak"]
    others = {path: body for path, body in data.items() if path not in lost}

    def job():
        restore(game)

    moments = every_moment(game, monkeypatch, tmp_path / "start", job, Damaged)
    for moment, _ in moments:
        assert "00001.lz4" in chunks_of(game), moment
        assert_safe(game, others)
        with monkeypatch.context() as patch:
            kill_at(patch, moment % 29, RESTORE_STEPS)
            with suppress(Killed, Damaged):
                finish(game)
        assert "00001.lz4" in chunks_of(game), moment
        assert_safe(game, others)
        with pytest.raises(Damaged) as caught:
            job()
        assert (caught.value.chunks, caught.value.files) == (["00001.lz4"], lost)
        assert on_disk(game) == others, moment
        assert chunks_of(game) == ["00001.lz4"]
        for path in lost:
            rewrite(game.install_dir / path, data[path], OLD + 99)
        if finish is resume:
            assert restore(game, once_accepted(game, "data/b.pak")) is False
            assert resume(game).completed
            assert on_disk(game) == {}
            assert_safe(game, data)
        assert restore(game)
        assert_restored(game, data, before)
    assert moment > 60


@pytest.mark.parametrize("finish", [restore, resume])
def test_killed_while_packing_again_on_a_damaged_chunk(
    quick_tools, packed, monkeypatch, tmp_path, finish
):
    game, data, before = packed
    store = Store(store_dir(game))
    flip(store.chunk_path("00001.lz4"))
    flip(store.chunk_path("00003.lz4"))
    bring_back(game, data, before, "a.pak", "data/b.pak", SPLIT)
    moments = every_moment(
        game, monkeypatch, tmp_path / "start", lambda: resume(game)
    )
    for moment, _ in moments:
        assert_safe(game, data)
        with monkeypatch.context() as patch:
            kill_at(patch, moment % 29, RESTORE_STEPS)
            with suppress(Killed):
                finish(game)
        if store.path.exists():
            assert_safe(game, data)
            if finish is resume:
                assert resume(game).completed
                assert on_disk(game) == {}
                assert_safe(game, data)
            assert restore(game)
        assert_restored(game, data, before)
    assert moment > 40


def test_killed_with_a_conflict_that_appears(
    quick_tools, packed, monkeypatch, tmp_path
):
    """Our own deletions must never make a Conflict look like the only copy."""
    game, *_ = packed
    target = game.install_dir / SPLIT

    def job():
        def reinstall(done, total):
            if done == total:
                rewrite(target, FOREIGN)

        restore(game, progress=reinstall)

    moments = every_moment(game, monkeypatch, tmp_path / "start", job, Conflict)
    appeared = 0
    for moment, _ in moments:
        if target.exists() and target.read_bytes() == FOREIGN:
            appeared += 1
            with pytest.raises(Conflict) as caught:
                restore(game)
            assert caught.value.paths == [SPLIT]
            assert target.read_bytes() == FOREIGN
            assert chunks_of(game) == ["00002.lz4", "00003.lz4", "00004.lz4"]
    assert appeared > 3


@pytest.mark.parametrize("state", ["packed", "folder gone", "touched files"])
@pytest.mark.parametrize("finish", [restore, resume])
def test_killed_at_any_step_loses_nothing_and_can_finish(
    quick_tools, packed, monkeypatch, tmp_path, state, finish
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

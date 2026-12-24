import copy
import errno
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from shrinkray_engine import methods, model, store as store_module
from shrinkray_engine.manifest import chunk_pieces
from shrinkray_engine.methods import METHODS, compress
from shrinkray_engine.model import (
    BadStore,
    Busy,
    Damaged,
    EngineError,
    InstallFolderMissing,
    LibraryMissing,
    NewerStore,
    NoSpace,
    OtherFolder,
    UnsafePath,
)
from shrinkray_engine.paths import (
    clean_parts,
    install_folder,
    part_path,
    resolve_inside,
)
from shrinkray_engine.store import (
    Store,
    check_missing_files,
    store_dir,
    stored_appids,
)

VERIFIED = {
    "event": "verified",
    "chunk": "00000.zst",
    "piece_hashes": ["a" * 64],
    "compressed_size": 3,
}
DROPPED = {"event": "dropped", "chunk": "00000.zst"}


def piece(chunk, offset, length):
    return {"chunk": chunk, "offset": offset, "length": length}


def one_file(path="a.bin", size=10):
    return {
        "path": path,
        "size": size,
        "mode": 0o644,
        "mtime_ns": 5,
        "pieces": [piece("00000.zst", 0, size)],
    }


def manifest_with(*files):
    return {
        "version": 1,
        "id": "a" * 32,
        "appid": 480,
        "name": "Fake Game",
        "install_dir": "Fake Game",
        "method": "balanced",
        "files": list(files) or [one_file()],
    }


@pytest.fixture
def store(tmp_path):
    (tmp_path / "steamapps").mkdir()
    return Store(tmp_path / "steamapps" / ".shrinkray" / "480")


@pytest.fixture
def filled(store):
    store.write_manifest(manifest_with())
    return store


def write_raw_manifest(store, manifest):
    store.write_manifest(manifest_with())
    (store.path / "manifest.json").write_text(json.dumps(manifest))


def test_errors_share_one_base():
    for error in (
        methods.ToolMissing,
        methods.ToolFailed,
        model.SourceChanged,
        model.NoSpace,
        model.AlreadyPacked,
        model.Damaged,
        model.Busy,
        model.BadStore,
        model.UnsafePath,
        model.BadInput,
        model.LibraryMissing,
        model.InstallFolderMissing,
        model.Conflict,
    ):
        assert issubclass(error, EngineError)
    assert methods.ToolFailed is model.ToolFailed
    assert Damaged("00001.zst").chunk == "00001.zst"


def test_store_dir(fake_game):
    game = fake_game({})
    assert store_dir(game) == game.library / "steamapps" / ".shrinkray" / "480"


# Manifest


def test_manifest_round_trip_leaves_no_temporary_file(store):
    manifest = manifest_with()
    store.write_manifest(manifest)
    assert store.read_manifest() == manifest
    assert os.listdir(store.path) == ["manifest.json"]


def test_names_that_are_not_utf8_survive(filled):
    name = os.fsdecode(b"caf\xe9 \xff\xfe/\xed\xa0\x80 \xe2\x80\xa8 '\"\n.pak")
    filled.write_manifest(manifest_with(one_file(name)))
    filled.append({"event": "deleted", "path": name})

    assert filled.read_manifest()["files"][0]["path"] == name
    assert filled.events() == [{"event": "deleted", "path": name}]
    assert os.fsencode(filled.events()[0]["path"]) == os.fsencode(name)


@pytest.mark.parametrize(
    "path", ["/etc/passwd", "../a", "a/../../b", "a//b", "./a", "a/", "", "a\0b", 7]
)
def test_unsafe_manifest_paths_are_refused(store, path):
    bad = manifest_with(one_file(path))
    with pytest.raises(UnsafePath):
        store.write_manifest(bad)
    write_raw_manifest(store, bad)
    with pytest.raises(UnsafePath):
        store.read_manifest()


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "/abs", None])
def test_unsafe_install_dir_is_refused(store, name):
    write_raw_manifest(store, {**manifest_with(), "install_dir": name})
    with pytest.raises(UnsafePath):
        store.read_manifest()


def broken_manifests():
    def changed(edit):
        manifest = copy.deepcopy(manifest_with(one_file("a"), one_file("b")))
        manifest["files"][1]["pieces"] = [piece("00000.zst", 10, 10)]
        edit(manifest)
        return manifest

    def file(manifest):
        return manifest["files"][1]

    return {
        "version": changed(lambda m: m.update(version=2)),
        "no id": changed(lambda m: m.pop("id")),
        "id that is no text": changed(lambda m: m.update(id=7)),
        "short id": changed(lambda m: m.update(id="a" * 31)),
        "id with a line end": changed(lambda m: m.update(id="a" * 32 + "\n")),
        "method": changed(lambda m: m.update(method="zip")),
        "no files": changed(lambda m: m.pop("files")),
        "same path twice": changed(lambda m: file(m).update(path="a")),
        "size not covered": changed(lambda m: file(m).update(size=11)),
        "no pieces": changed(lambda m: file(m).update(pieces=[], size=0)),
        "overlap": changed(lambda m: file(m)["pieces"][0].update(offset=9)),
        "gap": changed(lambda m: file(m)["pieces"][0].update(offset=11)),
        "chunk outside": changed(
            lambda m: file(m).update(pieces=[piece("../x.zst", 0, 10)])
        ),
        "chunk is the journal": changed(
            lambda m: file(m).update(pieces=[piece("journal.jsonl", 0, 10)])
        ),
        "not an object": [],
    }


@pytest.mark.parametrize("case", broken_manifests())
def test_broken_manifests_are_refused(store, case):
    write_raw_manifest(store, broken_manifests()[case])
    with pytest.raises(BadStore):
        store.read_manifest()


def test_unreadable_or_missing_manifest(filled, tmp_path):
    (filled.path / "manifest.json").write_bytes(b'{"version": 1, ')
    with pytest.raises(BadStore):
        filled.read_manifest()
    with pytest.raises(BadStore):
        Store(tmp_path / "nothing").read_manifest()


def test_manifest_with_the_empty_hashes_of_before_is_readable(store):
    old = manifest_with()
    old["files"][0]["pieces"][0]["sha256"] = None
    write_raw_manifest(store, old)
    assert store.read_manifest() == old


def test_failed_manifest_write_keeps_the_old_one(filled, monkeypatch):
    def full(fd):
        raise OSError(errno.ENOSPC, "full")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", full)
        with pytest.raises(NoSpace):
            filled.write_manifest(manifest_with(one_file("other")))

    assert filled.read_manifest() == manifest_with()
    assert os.listdir(filled.path) == ["manifest.json"]


# Journal


def test_missing_journal_is_empty(filled):
    assert filled.events() == []


@pytest.mark.parametrize(
    "tail", [b'{"event": "ver', b'{"event": "done"}', b"\0\0\0", b"\xff"]
)
def test_torn_last_line_is_ignored_and_does_not_harm_the_next(filled, tail):
    filled.append(VERIFIED)
    with open(filled.path / "journal.jsonl", "ab") as journal:
        journal.write(tail)

    assert filled.events() == [VERIFIED]
    filled.append(DROPPED)
    assert filled.events() == [VERIFIED, DROPPED]


def test_torn_only_line(filled):
    (filled.path / "journal.jsonl").write_bytes(b'{"ev')
    assert filled.events() == []
    filled.append(VERIFIED)
    assert filled.events() == [VERIFIED]


@pytest.mark.parametrize("line", [b'{"event": "ver', b"", b"[]", b"{}", b"\xff"])
def test_damaged_line_in_the_middle_is_an_error(filled, line):
    good = json.dumps(VERIFIED).encode()
    (filled.path / "journal.jsonl").write_bytes(b"\n".join([good, line, good, b""]))
    with pytest.raises(BadStore, match="line 2"):
        filled.events()


def test_append_is_flushed(filled, monkeypatch):
    synced = []
    real = os.fsync

    def recording(fd):
        synced.append(os.fstat(fd).st_ino)
        real(fd)

    monkeypatch.setattr(os, "fsync", recording)
    filled.append(VERIFIED)
    inode = (filled.path / "journal.jsonl").stat().st_ino
    assert synced == [inode, filled.path.stat().st_ino]


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EIO])
def test_an_event_that_was_not_flushed_is_taken_back(filled, monkeypatch, code):
    filled.append(VERIFIED)

    def failing(fd):
        raise OSError(code, "cannot flush")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", failing)
        with pytest.raises(NoSpace if code == errno.ENOSPC else OSError):
            filled.append(DROPPED)

    assert filled.events() == [VERIFIED]


# Chunks


def test_a_chunk_is_good_only_if_verified_last_and_intact(filled):
    chunk = "00000.zst"
    path = filled.chunk_path(chunk)
    path.write_bytes(b"abc")
    assert not filled.is_good(chunk, filled.verified())

    filled.append(VERIFIED)
    assert filled.is_good(chunk, filled.verified())

    filled.append(DROPPED)
    assert not filled.is_good(chunk, filled.verified())

    filled.append(VERIFIED)
    path.write_bytes(b"ab")
    assert not filled.is_good(chunk, filled.verified())
    path.unlink()
    assert not filled.is_good(chunk, filled.verified())


def test_malformed_verified_event_is_an_error(filled):
    filled.append({"event": "verified", "chunk": "00000.zst"})
    with pytest.raises(BadStore):
        filled.verified()


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize(
    "event",
    [
        {"event": "dropped"},
        {"event": "dropped", "path": "00000.zst"},
        {"event": "dropped", "chunk": 0},
        {"event": "dropped", "chunk": "a.bin"},
    ],
)
def test_malformed_dropped_event_is_an_error(filled, event):
    filled.append(VERIFIED)
    filled.append(event)
    with pytest.raises(BadStore):
        filled.verified()


def test_read_chunk_splits_and_checks_the_pieces(filled):
    method = METHODS["balanced"]
    chunk = "00000.zst"
    data = [b"a" * 3_000_000, b"b", b"c" * 500]
    compress(method, data, filled.chunk_path(chunk), None)
    lengths = [len(part) for part in data]
    hashes = [sha(part) for part in data]

    def read(lengths, hashes):
        result = [b""] * len(lengths)
        for index, block in filled.read_chunk(chunk, lengths, hashes, method, None):
            result[index] += block
        return result

    assert read(lengths, hashes) == data
    for bad_lengths, bad_hashes in (
        (lengths, [hashes[0], hashes[0], hashes[2]]),
        (lengths, hashes[:2]),
        (lengths[:2], hashes[:2]),
        (lengths + [1], hashes + [sha(b"x")]),
        ([*lengths[:2], 501], hashes),
    ):
        with pytest.raises(Damaged) as caught:
            read(bad_lengths, bad_hashes)
        assert caught.value.chunk == chunk

    filled.chunk_path(chunk).write_bytes(b"")
    with pytest.raises(Damaged):
        read(lengths, hashes)
    filled.chunk_path(chunk).unlink()
    with pytest.raises(Damaged):
        read(lengths, hashes)


def test_read_chunk_checks_a_piece_before_giving_the_next(filled):
    """A restore publishes a file as soon as the next one begins."""
    method = METHODS["fast"]
    compress(method, [b"aa", b"bb"], filled.chunk_path("00000.lz4"), None)
    hashes = [sha(b"xx"), sha(b"bb")]
    blocks = filled.read_chunk("00000.lz4", [2, 2], hashes, method, None)
    number, block = next(blocks)
    assert (number, bytes(block)) == (0, b"aa")
    with pytest.raises(Damaged):
        next(blocks)


def test_chunk_pieces_gives_the_place_in_each_file():
    big = one_file("big", 25)
    big["pieces"] = [piece("00000.zst", 0, 20), piece("00001.zst", 0, 5)]
    small = one_file("small", 7)
    small["pieces"] = [piece("00001.zst", 5, 7)]

    chunks = chunk_pieces(manifest_with(big, small))

    assert list(chunks) == ["00000.zst", "00001.zst"]
    assert [tuple(p) for p in chunks["00000.zst"]] == [(big, 0, 20)]
    assert [tuple(p) for p in chunks["00001.zst"]] == [(big, 20, 5), (small, 0, 7)]


def test_files_that_are_missing_must_be_in_good_chunks(filled, tmp_path):
    game_folder = tmp_path / "game"
    game_folder.mkdir()
    manifest = filled.read_manifest()
    with pytest.raises(Damaged):
        check_missing_files(filled, manifest, game_folder, {})

    filled.chunk_path("00000.zst").write_bytes(b"abc")
    check_missing_files(filled, manifest, game_folder, {"00000.zst": VERIFIED})
    (game_folder / "a.bin").write_bytes(b"x")
    check_missing_files(filled, manifest, game_folder, {})


# Lock


LOCKER = """
import sys
from shrinkray_engine.store import Store
with Store(sys.argv[1]).lock():
    print("locked", flush=True)
    sys.stdin.read()
"""


def test_second_worker_is_busy(store):
    with store.lock():
        with pytest.raises(Busy):
            with Store(store.path).lock():
                pass
    with store.lock():
        pass


def test_lock_works_between_processes_and_ends_with_the_holder(store):
    env = {**os.environ, "PYTHONPATH": str(Path(methods.__file__).parents[1])}
    with subprocess.Popen(
        [sys.executable, "-c", LOCKER, str(store.path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env=env,
    ) as child:
        assert child.stdout.readline() == b"locked\n"
        with pytest.raises(Busy):
            with store.lock():
                pass
        child.kill()
        child.wait()
        with store.lock():
            pass


def test_removing_the_store_keeps_the_lock_working(filled):
    with filled.lock():
        filled.remove()
        assert not filled.path.exists()
        with pytest.raises(Busy):
            with Store(filled.path).lock():
                pass
    assert os.listdir(filled.path.parent) == ["480.lock"]


def test_lock_without_the_library_creates_nothing(tmp_path):
    gone = tmp_path / "card" / "steamapps" / ".shrinkray" / "480"
    with pytest.raises(LibraryMissing):
        with Store(gone).lock():
            pass
    assert not (tmp_path / "card").exists()


# Leftovers


def test_clean_removes_only_this_games_leftovers(filled):
    filled.append(VERIFIED)
    filled.chunk_path("00000.zst").write_bytes(b"abc")
    filled.temporary().write_bytes(b"half")
    other = filled.path.parent / "4801.trash-0123456789abcdef"
    mine = filled.path.parent / "480.trash-0123456789abcdef"
    for trash in (other, mine):
        trash.mkdir()
        (trash / "00000.zst").write_bytes(b"x")

    filled.clean()

    assert sorted(os.listdir(filled.path)) == [
        "00000.zst",
        "journal.jsonl",
        "manifest.json",
    ]
    assert other.exists() and not mine.exists()


def test_interrupted_removal_never_looks_like_a_store(filled, monkeypatch):
    monkeypatch.setattr(store_module.shutil, "rmtree", lambda *a, **k: None)
    filled.remove()
    monkeypatch.undo()
    assert not filled.path.exists()
    assert len(os.listdir(filled.path.parent)) == 1
    filled.clean()
    assert os.listdir(filled.path.parent) == []


def test_trash_is_deleted_only_once_its_new_name_is_on_disk(filled, monkeypatch):
    parent = filled.path.parent
    trash = parent / "480.trash-0123456789abcdef"
    trash.mkdir()
    inode = parent.stat().st_ino
    log = []
    monkeypatch.setattr(os, "fsync", lambda fd: log.append(os.fstat(fd).st_ino))
    monkeypatch.setattr(
        store_module.shutil, "rmtree", lambda path, **k: log.append(path)
    )
    filled.clean()
    assert log == [inode, trash]


def test_part_files_are_unique_and_cleaned(tmp_path):
    root = tmp_path / "game"
    (root / "data").mkdir(parents=True)
    target = root / "data" / ("n" * 255)
    parts = {part_path(target) for _ in range(3)}
    assert len(parts) == 3
    for part in parts:
        assert part.parent == target.parent
        part.write_bytes(b"half")
    target.write_bytes(b"x")
    theirs = root / "data" / "save.shrinkray-part"
    theirs.write_bytes(b"x")

    clean_parts(root, manifest_with(one_file("data/" + target.name), one_file("no/x")))

    assert set((root / "data").iterdir()) == {target, theirs}


def test_parts_are_not_cleaned_through_a_symlink(tmp_path):
    root = tmp_path / "game"
    (root / "real").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "data").symlink_to(outside)
    theirs = part_path(outside / "x")
    ours = part_path(root / "real" / "x")
    theirs.write_bytes(b"x")
    ours.write_bytes(b"x")

    clean_parts(root, manifest_with(one_file("data/x"), one_file("real/x")))

    assert theirs.exists() and not ours.exists()


# Paths


def test_resolve_inside(tmp_path):
    root = tmp_path / "game"
    (root / "real").mkdir(parents=True)
    (root / "file").write_bytes(b"")
    (root / "link").symlink_to("real")

    assert resolve_inside(root, "real/-a b") == root / "real" / "-a b"
    assert resolve_inside(root, "gone/deep/x") == root / "gone" / "deep" / "x"
    for bad in ("link/x", "file/x", "../x", "/x"):
        with pytest.raises(UnsafePath):
            resolve_inside(root, bad)


def test_install_folder_must_be_a_real_folder_in_common(fake_game, tmp_path):
    game = fake_game({})
    common = game.library / "steamapps" / "common"
    assert install_folder(game) == common / "Fake Game"

    (common / "Linked").symlink_to("Fake Game")
    (common / "Fake Game" / "sub").mkdir()
    (common / "file").write_bytes(b"")
    for bad in (
        common / "Linked",
        common / "Fake Game" / "sub",
        common / "file",
        common / "..",
        common,
        tmp_path,
    ):
        with pytest.raises(UnsafePath):
            install_folder(replace(game, install_dir=bad))


def test_missing_install_folder_and_missing_library(fake_game):
    game = fake_game({})
    common = game.install_dir.parent
    with pytest.raises(InstallFolderMissing):
        install_folder(replace(game, install_dir=common / "gone"))
    game.install_dir.rmdir()
    common.rmdir()
    with pytest.raises(InstallFolderMissing):
        install_folder(game)
    common.parent.rmdir()
    with pytest.raises(LibraryMissing):
        install_folder(game)


def test_open_job_for_a_caller_that_can_recreate_the_folder(fake_game):
    game = fake_game({})
    store = Store(store_dir(game))
    store.write_manifest(manifest_with())
    game.install_dir.rmdir()
    with pytest.raises(InstallFolderMissing):
        store.open_job(game)

    job = store.open_job(game, folder_may_be_missing=True)

    assert job.folder == game.install_dir
    assert not job.folder.exists()
    game.install_dir.symlink_to(game.library)
    with pytest.raises(UnsafePath):
        store.open_job(game, folder_may_be_missing=True)


def test_open_job_refuses_another_games_store(fake_game):
    game = fake_game({})
    store = Store(store_dir(game))
    store.write_manifest(manifest_with())
    job = store.open_job(game)
    assert (job.manifest, job.folder, job.verified) == (
        manifest_with(),
        game.install_dir,
        {},
    )
    with pytest.raises(BadStore):
        store.open_job(replace(game, appid=481))
    renamed = game.install_dir.with_name("Other")
    renamed.mkdir()
    with pytest.raises(BadStore):
        store.open_job(replace(game, install_dir=renamed))


def test_open_job_flushes_what_a_killed_worker_left(fake_game, monkeypatch):
    game = fake_game({})
    store = Store(store_dir(game))
    store.write_manifest(manifest_with())
    # Written whole, but its writer was killed before it could flush it.
    (store.path / "journal.jsonl").write_text(json.dumps(VERIFIED) + "\n")
    synced = []
    monkeypatch.setattr(os, "fsync", lambda fd: synced.append(os.fstat(fd).st_ino))

    assert store.open_job(game).verified == {"00000.zst": VERIFIED}

    needed = [store.path / "journal.jsonl", store.path, *list(store.path.parents)[:2]]
    assert {path.stat().st_ino for path in needed} <= set(synced)


def test_the_stores_of_a_library(filled):
    stores = filled.path.parent
    appid = int(filled.path.name)
    with filled.lock():
        (stores / "77").mkdir()
        (stores / f"78.trash-{'0' * 16}").mkdir()
        (stores / "x").mkdir()
        (stores / "079").mkdir()
        assert stored_appids(stores.parent.parent) == sorted([77, appid])


def test_the_stores_of_a_library_without_any_or_gone(fake_game, tmp_path):
    assert stored_appids(fake_game({}).library) == []
    with pytest.raises(model.LibraryMissing):
        stored_appids(tmp_path / "card")


@pytest.mark.parametrize(
    "version, kind", [(2, NewerStore), (0, BadStore), ("2", BadStore)]
)
def test_a_manifest_of_another_version(tmp_path, version, kind):
    """One from a newer ShrinkRay is not damaged."""
    store = Store(tmp_path)
    changed = {**manifest_with(), "version": version, "new": "field"}
    (tmp_path / "manifest.json").write_text(json.dumps(changed))
    with pytest.raises(BadStore) as caught:
        store.read_manifest()
    assert type(caught.value) is kind


def test_whose_a_store_is(tmp_path):
    folder = tmp_path / "steamapps" / "common" / "Fake Game"
    game = model.Game(480, "Fake Game", tmp_path, folder, 0, 0)
    (tmp_path / "steamapps").mkdir()
    store = Store(store_dir(game))
    store.write_manifest(manifest_with())
    assert store.read_manifest_of(game)["appid"] == 480
    with pytest.raises(OtherFolder) as caught:
        store.read_manifest_of(replace(game, install_dir=folder.with_name("New")))
    assert (caught.value.before, caught.value.now) == ("Fake Game", "New")
    with pytest.raises(BadStore) as caught:
        store.read_manifest_of(replace(game, appid=481))
    assert type(caught.value) is BadStore

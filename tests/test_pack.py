import errno
import os
import random
import shutil
import sys
from collections import namedtuple

import pytest

from shrinkray_engine import pack as pack_module
from shrinkray_engine import store as store_module
from shrinkray_engine.kit import kit_size
from shrinkray_engine.manifest import chunk_pieces, new_archive_id
from shrinkray_engine.methods import METHODS, ToolMissing
from shrinkray_engine.model import (
    AlreadyPacked,
    BadInput,
    BadStore,
    Busy,
    Damaged,
    FileEntry,
    InstallFolderMissing,
    LibraryMissing,
    NoSpace,
    SourceChanged,
    UnsafePath,
)
from shrinkray_engine.pack import PackResult, continue_pack, pack, room_to_begin
from shrinkray_engine.paths import part_path
from shrinkray_engine.store import JOURNAL, MANIFEST, RESTORE_KIT, Store, store_dir
from shrinkray_engine.unpack import unpack

MB = 1 << 20
KB = 1 << 10
OLD = 1_600_000_000
FAST = METHODS["fast"]
WITHOUT_CHUNKS = [JOURNAL, MANIFEST, RESTORE_KIT]  # a store with nothing in it yet


def content(seed, size):
    half = random.Random(seed).randbytes(size // 2)
    return half + b"\0" * (size - len(half))


def never():
    return False


def quiet(done, total):
    pass


def stop_after(chunks):
    """A should_stop that lets the given number of chunks through."""
    calls = iter(range(sys.maxsize))
    return lambda: next(calls) >= chunks


def run(game, files, method=FAST, should_stop=never, progress=quiet, **options):
    options.setdefault("chunk_size", 64 * KB)
    return pack(game, files, method, None, progress, should_stop, **options)


def resume(game, should_stop=never):
    return continue_pack(game, None, quiet, should_stop)


def on_disk(game):
    root = game.install_dir
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def recoverable(game):
    """Every original byte string that is on disk or in good chunks."""
    found = on_disk(game)
    store = Store(store_dir(game))
    if not (store.path / "manifest.json").exists():
        return found
    manifest = store.read_manifest()
    verified = store.verified()
    packed = {}
    bad = set()
    for chunk, pieces in chunk_pieces(manifest).items():
        if not store.is_good(chunk, verified):
            bad.update(piece.file["path"] for piece in pieces)
            continue
        blocks = store.read_chunk(
            chunk,
            [piece.length for piece in pieces],
            verified[chunk]["piece_hashes"],
            METHODS[manifest["method"]],
            None,
        )
        for index, block in blocks:
            path = pieces[index].file["path"]
            packed[path] = packed.get(path, b"") + block
    for path, data in packed.items():
        if path not in bad:
            assert found.setdefault(path, data) == data
    return found


def room_for_kit(game, method=FAST):
    """What pack asks for on top of the room for a chunk."""
    manifest = {"name": game.name, "appid": game.appid, "method": method.id}
    return kit_size(Store(store_dir(game)), manifest, None)


def names(game):
    return [event["event"] for event in Store(store_dir(game)).events()]


@pytest.fixture
def small(fake_game):
    """Four files: two share a chunk, one is split, one is on its own."""
    data = {
        "a.pak": content(1, 20 * KB),
        "data/b.pak": content(2, 30 * KB),
        "data/deep/split.pak": content(3, 150 * KB),
        "-c 'q\" é.pak": content(4, 60 * KB),
    }
    game = fake_game({path: (body, OLD) for path, body in data.items()})
    return game, data


@pytest.mark.parametrize("method_id", list(METHODS))
def test_pack_replaces_originals_and_leaves_the_rest(fake_game, entries, method_id):
    big = content(1, 3 * MB + MB // 2)
    small = content(2, MB)
    game = fake_game(
        {
            "big.pak": (big, OLD),
            "data/one.pak": (small, OLD),
            "data/save.dat": (b"progress", OLD),
        }
    )
    (game.install_dir / "empty").mkdir()
    (game.install_dir / "link").symlink_to("data/save.dat")
    chosen = entries(game, "big.pak", "data/one.pak")
    steps = []

    result = run(
        game,
        chosen,
        METHODS[method_id],
        progress=lambda done, total: steps.append((done, total)),
        chunk_size=MB,
    )

    assert on_disk(game) == {"data/save.dat": b"progress", "link": b"progress"}
    assert (game.install_dir / "link").is_symlink()
    assert (game.install_dir / "empty").is_dir()
    assert recoverable(game)["big.pak"] == big
    assert recoverable(game)["data/one.pak"] == small

    store = Store(store_dir(game))
    chunks = list(store.path.glob("*." + METHODS[method_id].ext))
    total = len(big) + len(small)
    assert result == PackResult(True, total, sum(p.stat().st_size for p in chunks))
    assert result.compressed_bytes < total
    assert steps == sorted(steps) and steps[-1] == (total, total)
    # The tail of big.pak has no room for one.pak, which is not split.
    assert len(chunks) == 5
    assert names(game) == [
        "started", "verified", "verified", "verified", "verified", "verified", "done",
    ]  # fmt: skip
    assert store.events()[0]["job"] == store.events()[-1]["job"] == "pack"


def test_manifest_records_the_originals(small, entries):
    game, data = small
    listed = entries(game)
    run(game, listed)
    manifest = Store(store_dir(game)).read_manifest()
    assert manifest["install_dir"] == "Fake Game"
    assert (manifest["appid"], manifest["method"]) == (480, "fast")
    recorded = [
        FileEntry(f["path"], f["size"], f["mode"], f["mtime_ns"])
        for f in manifest["files"]
    ]
    assert recorded == listed
    pieces = [piece for file in manifest["files"] for piece in file["pieces"]]
    assert {tuple(piece) for piece in pieces} == {("chunk", "offset", "length")}
    assert str(game.library) not in (store_dir(game) / "manifest.json").read_text()


def test_every_step_is_on_disk_before_the_deletion(small, entries, monkeypatch):
    game, _ = small
    log = []
    store = Store(store_dir(game))
    known = lambda: {  # noqa: E731
        store.path.stat().st_ino: "folder",
        **{p.stat().st_ino: p.name for p in store.path.iterdir()},
    }

    def record(name, describe):
        real = getattr(os, name)

        def wrapper(*args, **kwargs):
            entry = describe(*args)
            if name == "fsync":
                real(*args, **kwargs)
            log.append(entry)
            return None if name == "fsync" else real(*args, **kwargs)

        monkeypatch.setattr(os, name, wrapper)

    def synced(fd):
        name = known().get(os.fstat(fd).st_ino, "other") if store.path.exists() else ""
        return "fsync " + ("temporary" if name.endswith(".tmp") else name)

    record("fsync", synced)
    record("replace", lambda a, b: f"replace {os.path.basename(b)}")
    record("unlink", lambda p: f"unlink {os.path.basename(p)}")

    run(game, entries(game, "a.pak"))

    start = log.index("replace manifest.json")
    steps = [entry for entry in log[start - 1 :] if entry != "fsync other"]
    chunk = steps.index("replace 00000.lz4")
    assert steps[:2] == ["fsync temporary", "replace manifest.json"]
    assert steps[2] == "fsync folder"
    assert "fsync journal.jsonl" in steps[3:chunk]
    assert steps[chunk - 1 : chunk + 5] == [
        "fsync temporary",
        "replace 00000.lz4",
        "fsync folder",
        "fsync journal.jsonl",
        "unlink a.pak",
        "fsync journal.jsonl",  # done
    ]
    assert len(steps) == chunk + 5


def test_split_file_is_deleted_only_after_its_last_piece(small, entries):
    game, data = small
    split = "data/deep/split.pak"
    for chunks in (1, 2):
        if chunks == 1:
            result = run(game, entries(game, split), should_stop=stop_after(1))
        else:
            result = resume(game, stop_after(2))
        assert not result.completed
        assert result.original_bytes == chunks * 64 * KB
        assert on_disk(game) == data
        assert names(game).count("verified") == chunks
    assert resume(game).completed
    assert split not in on_disk(game)
    assert recoverable(game) == data


def test_wrong_bytes_from_the_decompressor_delete_nothing(
    small, entries, monkeypatch
):
    game, data = small
    real = store_module.decompress

    def lying(*args):
        for block in real(*args):
            yield bytes([block[0] ^ 1]) + block[1:]

    with monkeypatch.context() as patch:
        patch.setattr(store_module, "decompress", lying)
        with pytest.raises(Damaged) as caught:
            run(game, entries(game))

    assert caught.value.chunk == "00000.lz4"
    assert on_disk(game) == data
    assert "verified" not in names(game)
    assert sorted(os.listdir(store_dir(game))) == WITHOUT_CHUNKS
    assert resume(game).completed
    assert recoverable(game) == data


@pytest.mark.parametrize("change", ["size", "mtime", "gone", "symlink", "hard link"])
def test_file_changed_after_scanning_is_kept(small, entries, change, tmp_path):
    game, data = small
    listed = entries(game)
    target = game.install_dir / "data/b.pak"
    if change == "size":
        target.write_bytes(b"new")
        os.utime(target, (OLD, OLD))
    elif change == "mtime":
        os.utime(target, (OLD, OLD + 1))
    elif change == "gone":
        target.unlink()
    elif change == "symlink":
        target.rename(tmp_path / "moved")
        target.symlink_to(tmp_path / "moved")
    else:
        os.link(target, tmp_path / "second")
    before = on_disk(game)

    with pytest.raises(SourceChanged, match="b.pak"):
        run(game, listed)

    assert on_disk(game) == before
    assert not store_dir(game).exists()


def test_file_changed_just_before_deletion_is_kept(small, entries, monkeypatch):
    game, data = small
    target = game.install_dir / "a.pak"
    real = Store.append

    def change_after_verified(store, event):
        real(store, event)
        if event["event"] == "verified":
            target.write_bytes(b"a new save")

    monkeypatch.setattr(Store, "append", change_after_verified)
    with pytest.raises(SourceChanged, match="a.pak"):
        run(game, entries(game, "a.pak"))

    assert "verified" in names(game)
    assert on_disk(game) == {**data, "a.pak": b"a new save"}


def test_file_changed_between_chunks_is_not_read_as_the_old_one(small, entries):
    game, data = small
    split = game.install_dir / "data/deep/split.pak"
    run(game, entries(game, "data/deep/split.pak"), should_stop=stop_after(1))
    os.utime(split, (OLD + 9, OLD + 9))
    with pytest.raises(SourceChanged):
        resume(game)
    assert on_disk(game) == data


def verified_chunks(game):
    return [
        event["chunk"]
        for event in Store(store_dir(game)).events()
        if event["event"] == "verified"
    ]


def rewrite(path, body, mtime=OLD):
    path.write_bytes(body)
    os.utime(path, (mtime, mtime))


@pytest.mark.parametrize("change", ["changed", "changed and put back", "removed"])
def test_file_changed_while_it_is_read(fake_game, entries, change):
    body = content(1, 3 * MB)
    game = fake_game({"a.pak": (body, OLD)})
    target = game.install_dir / "a.pak"
    calls = []

    def meddle(done, total):
        calls.append(done)
        if len(calls) == 1:
            with open(target, "r+b") as file:
                file.seek(2 * MB)
                file.write(b"B" * MB)
            if change == "removed":
                target.unlink()
        elif len(calls) == 3 and change == "changed and put back":
            rewrite(target, body)

    with pytest.raises(SourceChanged, match="a.pak"):
        run(game, entries(game), progress=meddle, chunk_size=4 * MB)

    assert len(calls) == 3
    assert verified_chunks(game) == []
    assert sorted(os.listdir(store_dir(game))) == WITHOUT_CHUNKS
    if change == "changed and put back":
        assert resume(game).completed
        assert recoverable(game) == {"a.pak": body}


def test_file_swapped_as_it_is_opened(small, entries, monkeypatch, tmp_path):
    """The file that is checked must be the file that is read.

    Swapping the whole folder leaves no trace on the real file itself.
    """
    game, data = small
    folder = game.install_dir / "data"
    other = tmp_path / "other"
    other.mkdir()
    (other / "b.pak").write_bytes(b"B" * len(data["data/b.pak"]))

    def swapping_open(path, *args, **kwargs):
        if os.fspath(path) != str(folder / "b.pak"):
            return open(path, *args, **kwargs)
        folder.rename(tmp_path / "aside")
        other.rename(folder)
        file = open(path, *args, **kwargs)
        folder.rename(other)
        (tmp_path / "aside").rename(folder)
        return file

    monkeypatch.setattr(pack_module, "open", swapping_open, raising=False)
    with pytest.raises(SourceChanged):
        run(game, entries(game, "data/b.pak"))
    assert verified_chunks(game) == []
    assert on_disk(game) == data


@pytest.mark.parametrize("same_run", [True, False])
def test_file_swapped_between_its_chunks(fake_game, entries, same_run):
    """Same size and time, other bytes: chunks must never mix the two."""
    new = content(2, 128 * KB)
    game = fake_game({"a.pak": (content(1, 128 * KB), OLD)})
    checks = []

    def swap_at_second_check():
        checks.append(1)
        if len(checks) == 2:
            rewrite(game.install_dir / "a.pak", new)
            return not same_run
        return False

    with pytest.raises(SourceChanged):
        run(game, entries(game), should_stop=swap_at_second_check)
        resume(game)

    assert verified_chunks(game) == ["00000.lz4"]
    assert on_disk(game) == {"a.pak": new}


def test_remade_chunk_must_match_the_later_ones(fake_game, entries):
    """An interrupted restore dropped the first chunk; then the file changed."""
    new = content(2, 128 * KB)[::-1]
    game = fake_game({"a.pak": (content(1, 128 * KB), OLD)})
    run(game, entries(game))
    Store(store_dir(game)).append({"event": "dropped", "chunk": "00000.lz4"})
    rewrite(game.install_dir / "a.pak", new)

    with pytest.raises(SourceChanged):
        resume(game)

    assert list(Store(store_dir(game)).verified()) == ["00001.lz4"]
    assert on_disk(game) == {"a.pak": new}


def test_file_swapped_after_the_later_chunks_were_compared(
    fake_game, entries, monkeypatch
):
    new = content(2, 128 * KB)[::-1]
    game = fake_game({"a.pak": (content(1, 128 * KB), OLD)})
    run(game, entries(game))
    Store(store_dir(game)).append({"event": "dropped", "chunk": "00000.lz4"})
    rewrite(game.install_dir / "a.pak", content(1, 128 * KB))
    real = pack_module._Packer._compare_other_chunks

    def then_swap(packer, *args):
        result = real(packer, *args)
        rewrite(game.install_dir / "a.pak", new)
        return result

    monkeypatch.setattr(pack_module._Packer, "_compare_other_chunks", then_swap)
    with pytest.raises(SourceChanged):
        resume(game)

    assert list(Store(store_dir(game)).verified()) == ["00001.lz4"]
    assert on_disk(game) == {"a.pak": new}


def test_file_that_does_not_match_its_good_chunks_is_kept(small, entries):
    """A restore gave the file back, then something changed it unseen."""
    game, data = small
    run(game, entries(game, "a.pak"))
    target = game.install_dir / "a.pak"
    rewrite(target, b"B" * len(data["a.pak"]))
    with pytest.raises(SourceChanged, match="a.pak"):
        resume(game)
    assert target.exists()

    rewrite(target, data["a.pak"])
    assert resume(game).completed
    assert not target.exists()


def test_file_swapped_just_before_deletion_is_kept(small, entries, monkeypatch):
    game, data = small
    target = game.install_dir / "a.pak"
    real = Store.append

    def swap_after_verified(store, event):
        real(store, event)
        if event["event"] == "verified":
            rewrite(target, b"B" * len(data["a.pak"]))

    monkeypatch.setattr(Store, "append", swap_after_verified)
    with pytest.raises(SourceChanged, match="a.pak"):
        run(game, entries(game, "a.pak"))
    assert target.read_bytes() == b"B" * len(data["a.pak"])


def test_file_touched_after_the_last_comparison_is_kept(
    small, entries, monkeypatch
):
    game, data = small
    target = game.install_dir / "a.pak"
    real = pack_module._Packer._check_good_pieces

    def then_touch(packer, file):
        real(packer, file)
        if Store(store_dir(game)).verified():
            rewrite(target, b"B" * len(data["a.pak"]))

    monkeypatch.setattr(pack_module._Packer, "_check_good_pieces", then_touch)
    with pytest.raises(SourceChanged, match="a.pak"):
        run(game, entries(game, "a.pak"))
    assert target.read_bytes() == b"B" * len(data["a.pak"])


def test_chunks_of_earlier_runs_are_compared_one_at_a_time(small, entries):
    """So that a stop does not have to wait for a whole big file."""
    game, data = small
    path = "data/deep/split.pak"
    run(game, entries(game, path), should_stop=stop_after(1))
    rewrite(game.install_dir / path, data[path][::-1])
    with pytest.raises(SourceChanged):
        resume(game, stop_after(1))


@pytest.mark.parametrize("first_dropped", [False, True])
def test_big_file_given_back_is_hashed_one_chunk_at_a_time(
    small, entries, monkeypatch, first_dropped
):
    """An undone restore must notice a stop between the chunks of a file."""
    game, data = small
    path = "data/deep/split.pak"
    run(game, entries(game, path))
    rewrite(game.install_dir / path, data[path])
    if first_dropped:
        Store(store_dir(game)).append({"event": "dropped", "chunk": "00000.lz4"})
    offsets = []
    real = pack_module.Originals.read

    def noting(originals, piece):
        offsets.append(piece.file_offset)
        yield from real(originals, piece)

    monkeypatch.setattr(pack_module.Originals, "read", noting)
    for checks in (1, 2):
        offsets.clear()
        assert not resume(game, stop_after(checks)).completed
        assert len(offsets) == (checks - 1 if first_dropped else checks)
    assert on_disk(game) == data
    steps = []
    offsets.clear()
    result = continue_pack(game, None, lambda *step: steps.append(step), never)
    assert result.completed
    assert steps == sorted(steps) and steps[-1] == (150 * KB, 150 * KB)
    assert sorted(offsets) == [0, 64 * KB, 128 * KB]
    assert recoverable(game) == data


def test_progress_moves_while_a_chunk_is_checked_again(fake_game, entries):
    body = content(1, 4 * MB)
    game = fake_game({"a.pak": (body, OLD)})
    run(game, entries(game), chunk_size=4 * MB)
    rewrite(game.install_dir / "a.pak", body)
    steps = []
    continue_pack(game, None, lambda *step: steps.append(step), never)
    assert steps == sorted(steps) and steps[-1] == (4 * MB, 4 * MB)
    assert len(set(steps)) >= 8  # four blocks hashed, four decoded


def test_progress_never_goes_back_when_a_chunk_is_made_again(fake_game, entries):
    body = content(1, 4 * MB)
    game = fake_game({"a.pak": (body, OLD)})
    run(game, entries(game), chunk_size=4 * MB)
    rewrite(game.install_dir / "a.pak", body)
    chunk = Store(store_dir(game)).chunk_path("00000.lz4")
    chunk.write_bytes(b"x" * chunk.stat().st_size)
    steps = []
    assert continue_pack(game, None, lambda *step: steps.append(step), never)
    assert steps == sorted(steps) and steps[-1] == (4 * MB, 4 * MB)
    assert recoverable(game) == {"a.pak": body}


def test_a_piece_of_a_missing_file_never_matches(small, entries):
    game, _ = small
    run(game, entries(game, "a.pak"))
    pieces = chunk_pieces(Store(store_dir(game)).read_manifest())["00000.lz4"]
    originals = pack_module.Originals(game.install_dir)
    with pytest.raises(SourceChanged, match="gone"):
        originals.check(pieces[0], "0" * 64, lambda count: None)


def test_file_that_comes_back_to_an_unchecked_chunk_is_kept(small, entries):
    """Its first chunks were passed while it was gone, so not checked."""
    game, data = small
    path = "data/deep/split.pak"
    run(game, entries(game, path))

    def come_back(done, total):
        if done == 128 * KB:
            rewrite(game.install_dir / path, data[path])

    with pytest.raises(SourceChanged, match="split.pak"):
        continue_pack(game, None, come_back, never)
    assert on_disk(game) == data


def test_event_with_too_few_hashes_vouches_for_nothing(small, entries):
    game, data = small
    run(game, entries(game, "a.pak", "data/b.pak"))
    store = Store(store_dir(game))
    event = store.verified()["00000.lz4"]
    store.append({**event, "piece_hashes": event["piece_hashes"][:1]})
    rewrite(game.install_dir / "a.pak", data["a.pak"])
    with pytest.raises(Damaged):
        resume(game)
    assert (game.install_dir / "a.pak").exists()


def test_harmless_change_of_attributes_does_not_stop_a_split_file(small, entries):
    game, data = small
    split = game.install_dir / "data/deep/split.pak"
    run(game, entries(game, "data/deep/split.pak"), should_stop=stop_after(1))
    split.chmod(0o600)
    assert resume(game).completed
    assert recoverable(game) == data


def test_a_chunk_lost_before_the_end_is_not_success(small, entries):
    game, _ = small
    lost = Store(store_dir(game)).chunk_path("00000.lz4")

    def lose(done, total):
        if done == total and lost.exists():
            lost.unlink()

    with pytest.raises(Damaged) as caught:
        run(game, entries(game, "data/deep/split.pak"), progress=lose)

    assert caught.value.chunk == "00000.lz4"
    assert "done" not in names(game)
    assert (game.install_dir / "data/deep/split.pak").exists()


def test_a_file_that_comes_back_before_the_end_is_not_success(small, entries):
    game, data = small
    target = game.install_dir / "-c 'q\" é.pak"

    def reinstall(done, total):
        if done == total:
            target.write_bytes(b"from Steam")

    with pytest.raises(SourceChanged):
        run(game, entries(game), progress=reinstall)
    assert "done" not in names(game)
    assert target.read_bytes() == b"from Steam"


def full_disk(*args, **kwargs):
    raise OSError(errno.ENOSPC, "No space left on device")


def test_full_disk_while_compressing(small, entries, monkeypatch):
    game, data = small

    def half_written(method, pieces, dest, bin_dir, on_wait):
        dest.write_bytes(b"half")
        full_disk()

    with monkeypatch.context() as patch:
        patch.setattr(pack_module, "compress", half_written)
        with pytest.raises(NoSpace):
            run(game, entries(game))

    assert on_disk(game) == data
    assert sorted(os.listdir(store_dir(game))) == WITHOUT_CHUNKS
    assert resume(game).completed
    assert recoverable(game) == data


@pytest.mark.parametrize("event", ["started", "verified", "done"])
def test_full_disk_while_writing_the_journal(small, entries, monkeypatch, event):
    game, data = small
    real = os.fsync
    journal = store_dir(game) / "journal.jsonl"

    def failing(fd):
        if journal.exists() and os.fstat(fd).st_ino == journal.stat().st_ino:
            if f'"{event}"'.encode() in journal.read_bytes().split(b"\n")[-2:][0]:
                full_disk()
        real(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", failing)
        with pytest.raises(NoSpace):
            run(game, entries(game))

    assert event not in names(game)
    assert recoverable(game) == data
    assert resume(game).completed
    assert recoverable(game) == data


Usage = namedtuple("Usage", "total used free")


@pytest.mark.parametrize(
    "free, ratio, enough",
    [
        (64 * KB, 0.4, True),
        (64 * KB - 1, 0.4, False),
        (75 * KB, 0.5, True),
        (75 * KB - 1, 0.5, False),
        (150 * KB - 1, 1.0, False),
    ],
)
def test_free_space_is_checked_first(
    small, entries, monkeypatch, free, ratio, enough
):
    game, data = small
    free += room_for_kit(game)
    monkeypatch.setattr(
        pack_module.shutil, "disk_usage", lambda path: Usage(MB, 0, free)
    )
    if enough:
        assert run(game, entries(game), expected_ratio=ratio).completed
    else:
        with pytest.raises(NoSpace):
            run(game, entries(game), expected_ratio=ratio)
        assert on_disk(game) == data
        assert not store_dir(game).exists()


def test_stopping_before_the_first_chunk_and_finishing(small, entries):
    game, data = small
    assert run(game, entries(game), should_stop=lambda: True) == PackResult(
        False, 0, 0
    )
    assert on_disk(game) == data
    result = resume(game)
    assert result.completed
    assert result.original_bytes == sum(map(len, data.values()))
    assert on_disk(game) == {}
    assert recoverable(game) == data
    assert names(game)[-1] == "done"


def test_a_dropped_chunk_is_not_trusted(small, entries):
    """An interrupted restore put the files back and dropped their chunk."""
    game, data = small
    listed = entries(game, "a.pak")
    run(game, listed)
    store = Store(store_dir(game))
    store.append({"event": "dropped", "chunk": "00000.lz4"})

    with pytest.raises(Damaged):
        resume(game)

    (game.install_dir / "a.pak").write_bytes(data["a.pak"])
    os.utime(game.install_dir / "a.pak", (OLD, OLD))
    store.chunk_path("00000.lz4").write_bytes(b"garbage from another time")
    assert resume(game).completed
    assert "a.pak" not in on_disk(game)
    assert recoverable(game) == data


def test_a_lost_chunk_is_dropped_before_it_is_made_again(small, entries):
    game, data = small
    run(game, entries(game, "data/deep/split.pak"), should_stop=stop_after(2))
    store = Store(store_dir(game))
    store.chunk_path("00000.lz4").write_bytes(b"cut")

    assert resume(game).completed

    events = store.events()
    dropped = events.index({"event": "dropped", "chunk": "00000.lz4"})
    again = [
        i
        for i, event in enumerate(events)
        if event["event"] == "verified" and event["chunk"] == "00000.lz4"
    ]
    assert again[0] < dropped < again[1]
    assert recoverable(game) == data


def test_missing_file_without_good_chunks_deletes_nothing(small, entries):
    game, data = small
    run(game, entries(game), should_stop=lambda: True)
    (game.install_dir / "data/deep/split.pak").unlink()
    before = on_disk(game)
    with pytest.raises(Damaged):
        resume(game)
    assert on_disk(game) == before


def test_second_worker_gets_busy(small, entries):
    game, data = small
    with Store(store_dir(game)).lock():
        with pytest.raises(Busy):
            run(game, entries(game))
        with pytest.raises(Busy):
            resume(game)
    assert on_disk(game) == data


def test_existing_store_is_not_packed_over(small, entries):
    game, _ = small
    run(game, entries(game, "a.pak"))
    with pytest.raises(AlreadyPacked):
        run(game, entries(game))


def test_store_from_a_crash_before_the_manifest_is_reused(small, entries):
    game, data = small
    store = Store(store_dir(game))
    store.path.mkdir(parents=True)
    store.temporary().write_bytes(b'{"version"')
    assert run(game, entries(game)).completed
    assert recoverable(game) == data


@pytest.mark.parametrize("leftover", ["journal.jsonl", "00000.zst", "other"])
def test_store_with_data_but_no_manifest_is_left_alone(small, entries, leftover):
    game, data = small
    path = store_dir(game) / leftover
    path.parent.mkdir(parents=True)
    path.write_bytes(b"precious")
    with pytest.raises(BadStore):
        run(game, entries(game))
    assert path.read_bytes() == b"precious"
    assert on_disk(game) == data


def test_damaged_manifest_is_left_alone(small, entries):
    game, data = small
    path = store_dir(game) / "manifest.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"{")
    for job in (lambda: run(game, entries(game)), lambda: resume(game)):
        with pytest.raises(BadStore):
            job()
    assert path.read_bytes() == b"{"


def test_nothing_to_continue(small):
    game, data = small
    with pytest.raises(BadStore):
        resume(game)
    assert on_disk(game) == data


@pytest.mark.parametrize("path", ["../outside", "/etc/hosts", "linked/x"])
def test_paths_that_leave_the_game_are_refused(small, path):
    game, data = small
    outside = game.install_dir.parent / "outside"
    outside.write_bytes(b"x")
    folder = game.library / "elsewhere"
    folder.mkdir()
    (folder / "x").write_bytes(b"x")
    (game.install_dir / "linked").symlink_to(folder)
    with pytest.raises(UnsafePath):
        run(game, [FileEntry(path, 1, 0o644, 0)])
    assert outside.exists() and (folder / "x").exists()
    assert not store_dir(game).exists()


def test_folder_replaced_by_a_symlink_during_the_job(small, entries, tmp_path):
    game, data = small
    run(game, entries(game, "a.pak", "data/b.pak"), should_stop=lambda: True)
    moved = tmp_path / "moved"
    (game.install_dir / "data").rename(moved)
    (game.install_dir / "data").symlink_to(moved)
    with pytest.raises(UnsafePath):
        resume(game)
    assert (moved / "b.pak").read_bytes() == data["data/b.pak"]


def test_bad_input_names_the_file_and_creates_no_store(small, entries):
    game, _ = small
    (game.install_dir / "empty.pak").write_bytes(b"")
    for files, options, message in (
        ([], {}, "no files"),
        (entries(game, "a.pak", "empty.pak"), {}, "empty.pak"),
        (entries(game, "a.pak", "data/b.pak", "a.pak"), {}, "a.pak"),
        (entries(game, "a.pak"), {"chunk_size": 0}, "chunk size"),
    ):
        with pytest.raises(BadInput, match=message) as caught:
            run(game, files, **options)
        assert isinstance(caught.value, ValueError)
        assert not store_dir(game).exists()


def test_missing_library_and_folder_are_told_apart(small, entries):
    game, _ = small
    listed = entries(game)
    jobs = (lambda: run(game, listed), lambda: resume(game))

    game.install_dir.rename(game.library / "aside")
    for job in jobs:
        with pytest.raises(InstallFolderMissing):
            job()

    game.library.rename(game.library.with_name("card taken out"))
    for job in jobs:
        with pytest.raises(LibraryMissing):
            job()
    assert not game.library.exists()


def test_missing_tool_creates_no_store(small, entries, monkeypatch):
    game, _ = small
    monkeypatch.setenv("PATH", "/nonexistent")
    with pytest.raises(ToolMissing):
        run(game, entries(game))
    assert not store_dir(game).exists()


def test_leftover_parts_of_a_restore_are_removed(small, entries):
    game, data = small
    run(game, entries(game), should_stop=lambda: True)
    part_path(game.install_dir / "data/b.pak").write_bytes(b"half")
    assert resume(game).completed
    assert on_disk(game) == {}


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS refuses such names")
def test_file_name_that_is_not_utf8(fake_game, entries):
    name = os.fsdecode(b"caf\xe9\xff.pak")
    game = fake_game({name: (b"x" * 1000, OLD)})
    assert run(game, entries(game)).completed
    assert recoverable(game) == {name: b"x" * 1000}


class Killed(BaseException):
    """Stands for SIGKILL: once raised, no wrapped call does anything."""


STEPS = ("mkdir", "replace", "unlink", "fsync", "ftruncate")


def kill_at(patch, moment, steps=STEPS):
    """Die at the given moment, counting before and after every step."""
    count = iter(range(sys.maxsize))

    def tick():
        if next(count) >= moment:
            raise Killed

    for name in steps:

        def wrapper(*args, _real=getattr(os, name), **kwargs):
            tick()
            result = _real(*args, **kwargs)
            tick()
            return result

        patch.setattr(os, name, wrapper)


def test_killed_at_any_step_loses_nothing_and_can_finish(
    small, entries, monkeypatch
):
    game, data = small
    listed = entries(game)
    moment = 0
    while True:
        with monkeypatch.context() as patch:
            kill_at(patch, moment)
            try:
                run(game, listed)
                break
            except Killed:
                pass
        assert recoverable(game) == data, moment

        # Killed again while continuing, at a different step each time.
        with monkeypatch.context() as patch:
            kill_at(patch, moment % 23)
            try:
                resume(game)
            except (Killed, BadStore):
                pass
        assert recoverable(game) == data, moment

        if (store_dir(game) / "manifest.json").exists():
            assert resume(game).completed
        else:
            assert run(game, listed).completed
        assert on_disk(game) == {}
        assert recoverable(game) == data
        assert not [n for n in os.listdir(store_dir(game)) if n.endswith(".tmp")]

        Store(store_dir(game)).remove()
        for path, body in data.items():
            (game.install_dir / path).write_bytes(body)
            os.utime(game.install_dir / path, (OLD, OLD))
        moment += 1
    assert moment > 60


@pytest.mark.parametrize("ratio", [1.0, 0.5, 0.01])
def test_the_room_to_begin_is_what_a_pack_asks_for(small, entries, monkeypatch, ratio):
    """A caller can refuse before a long check, not after it."""
    game, _ = small
    files = entries(game)
    room = room_to_begin(files, ratio, 64 * KB)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: Usage(room, 0, room - 1))
    with pytest.raises(NoSpace) as caught:
        run(game, files, expected_ratio=ratio)
    kit = caught.value.needed - room
    assert kit == room_for_kit(game)


def test_every_archive_has_an_id_that_stays(small, entries):
    """Also when its work is stopped, continued and turned back."""
    game, _ = small
    ids = set()
    for _ in range(2):
        assert not run(game, entries(game), should_stop=stop_after(3)).completed
        archive_id = Store(store_dir(game)).read_manifest()["id"]
        ids.add(archive_id)
        assert resume(game).completed
        assert not unpack(game, None, quiet, stop_after(3))
        assert Store(store_dir(game)).read_manifest()["id"] == archive_id
        assert resume(game).completed
        assert Store(store_dir(game)).read_manifest()["id"] == archive_id
        assert unpack(game, None, quiet, never)
    assert len(ids) == 2


def test_the_caller_can_choose_the_id(small, entries):
    """So it can note it before there is an archive."""
    game, _ = small
    with pytest.raises(BadInput):
        run(game, entries(game), archive_id="x")
    assert not store_dir(game).exists()
    archive_id = new_archive_id()
    assert run(game, entries(game), archive_id=archive_id).completed
    assert Store(store_dir(game)).read_manifest()["id"] == archive_id

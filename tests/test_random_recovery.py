"""Random mixes of damage, kills, stops, passing errors and retries.

Stops come at every block, so also inside a chunk. Files are altered without a
change of size or time.

Each seed plays one game's story. SHRINKRAY_SEEDS=400 plays more of them.
"""

import os
import random
from contextlib import suppress

import pytest
from test_pack import OLD, Killed, kill_at, never, on_disk, quiet, rewrite, run
from test_pack import resume as pack_again
from test_pack import small  # noqa: F401
from test_pack import stop_after
from test_unpack import (
    RESTORE_STEPS,
    alter,
    assert_restored,
    attributes,
    chunks_of,
    flip,
    quick_tools,  # noqa: F401
    restore,
    roomy_drive,  # noqa: F401
)

from shrinkray_engine import control, recover
from shrinkray_engine import store as store_module
from shrinkray_engine.manifest import chunk_pieces
from shrinkray_engine.methods import METHODS
from shrinkray_engine.model import Conflict, Damaged, SourceChanged, ToolFailed
from shrinkray_engine.recover import State
from shrinkray_engine.store import Store, store_dir

SEEDS = int(os.environ.get("SHRINKRAY_SEEDS", "40"))
# Seeds 80 and 88 catch deleting files on the strength of a chunk that was
# damaged since its check. 88 also catches giving up a good chunk for a file
# that only has the original's size and time.
FIRST_SEED = 80
STEPS_IN_A_STORY = 14
PACKS = (State.PACKING, State.PACKED)


def resume(game, should_stop):
    return recover.resume(game, None, quiet, should_stop)


def undo(game, should_stop):
    return recover.undo(game, None, quiet, should_stop)


JOBS = {"unpack": restore, "pack": pack_again, "resume": resume, "undo": undo}


def available(game):
    """For each file, what is on disk and what really comes out of its chunks."""
    found = {path: [body] for path, body in on_disk(game).items()}
    store = Store(store_dir(game))
    if not (store.path / "manifest.json").exists():
        return found
    verified = store.verified()
    unpacked = {}
    bad = set()
    for chunk, pieces in chunk_pieces(store.read_manifest()).items():
        paths = [piece.file["path"] for piece in pieces]
        if not store.is_good(chunk, verified):
            bad.update(paths)
            continue
        lengths = [piece.length for piece in pieces]
        hashes = verified[chunk]["piece_hashes"]
        try:
            for number, block in store.read_chunk(
                chunk, lengths, hashes, METHODS["fast"], None
            ):
                path = paths[number]
                unpacked[path] = unpacked.get(path, b"") + bytes(block)
        except Damaged:
            bad.update(paths)
    for path, body in unpacked.items():
        if path not in bad:
            found.setdefault(path, []).append(body)
    return found


class Story:
    """One game, with what happened to it so far."""

    def __init__(self, game, data, seed, monkeypatch):
        self.game = game
        self.data = dict(data)  # what each file should hold in the end
        self.altered = {}  # files of which good chunks hold the true version
        self.random = random.Random(seed)
        self.monkeypatch = monkeypatch
        self.lost = set()  # files that the damage done here took away
        self.log = [f"seed {seed}"]
        self.error_rate = 0
        real = store_module.decompress

        def decompress(*args):
            if self.random.random() < self.error_rate:
                raise ToolFailed("a passing error")
            yield from real(*args)

        monkeypatch.setattr(store_module, "decompress", decompress)

    def is_over(self):
        return not (store_dir(self.game) / "manifest.json").exists()

    def attempt(self, name, job):
        """Run a job that may be stopped, killed, or meet passing errors."""
        self.error_rate = self.random.choice([0, 0, 0.4])
        end = self.random.choice(["finish", "stop", "kill"])
        after = self.random.randrange(60 if end == "stop" else 120)
        ask_every = self.random.choice([1, 1 << 20]) if end == "stop" else 1 << 20
        before = recover.inspect(store_dir(self.game))
        result = None
        with self.monkeypatch.context() as patch:
            patch.setattr(control, "ASK_EVERY", ask_every)
            if ask_every > 1:
                after %= 8 if end == "stop" else 120
            if end == "kill":
                kill_at(patch, after, RESTORE_STEPS)
            try:
                result = job(stop_after(after) if end == "stop" else never)
            except (Killed, Conflict, Damaged, SourceChanged) as error:
                result = repr(error)
        self.log.append((name, end, after, self.error_rate, str(result)))
        self.error_rate = 0
        if result is True and name in ("resume", "undo"):
            forth = before is State.RESTORING if name == "undo" else before in PACKS
            end = State.PACKED if forth else State.NONE
            assert recover.inspect(store_dir(self.game)) is end, self.log

    def damage(self):
        chunks = chunks_of(self.game)
        if not chunks:
            return
        chunk = self.random.choice(chunks)
        flip(Store(store_dir(self.game)).chunk_path(chunk))
        self.note_losses()
        self.log.append(("damage", chunk))

    def note_losses(self):
        left = available(self.game)
        self.lost |= {
            path for path, body in self.data.items() if body not in left.get(path, [])
        }

    def alter(self):
        """Change a file that is there, keeping its size and time."""
        there = sorted(set(on_disk(self.game)) & set(self.data))
        if not there:
            return
        path = self.random.choice(there)
        target = self.game.install_dir / path
        alter(target, self.random.randrange(len(self.data[path])))
        if self.is_covered(path):
            self.altered[path] = target.read_bytes()
        else:  # it is the only whole copy, so it is what has to survive
            self.data[path] = target.read_bytes()
            self.lost.discard(path)
        self.note_losses()
        self.log.append(("alter", path))

    def is_covered(self, path):
        """Whether the engine must take the chunks for a whole second copy."""
        if self.is_over():
            return False
        store = Store(store_dir(self.game))
        verified = store.verified()
        return all(
            store.is_good(chunk, verified)
            for chunk, pieces in chunk_pieces(store.read_manifest()).items()
            if any(piece.file["path"] == path for piece in pieces)
        )

    def steam_verify(self):
        """Steam downloads every file that is wrong or not there."""
        there = on_disk(self.game)
        for path, body in self.data.items():
            if path not in there or path in self.altered:
                target = self.game.install_dir / path
                target.unlink(missing_ok=True)
                rewrite(target, body, OLD + 99)
        self.lost.clear()
        self.altered.clear()
        self.log.append("steam verify")

    def check(self):
        left = available(self.game)
        for path, body in self.data.items():
            if path not in self.lost:
                assert body in left.get(path, []), (path, self.log)
        for path, body in self.altered.items():
            assert body in left.get(path, []), (path, self.log)
        state = recover.inspect(store_dir(self.game))
        assert (state is State.NONE) == self.is_over(), self.log


@pytest.mark.parametrize("seed", range(FIRST_SEED, FIRST_SEED + SEEDS))
def test_only_damaged_files_are_ever_lost(  # noqa: F811
    quick_tools, small, entries, monkeypatch, seed
):
    game, data = small
    for number, path in enumerate(sorted(data)):
        os.utime(game.install_dir / path, ns=(1, OLD * 10**9 + 123456789 + number))
        os.chmod(game.install_dir / path, (0o644, 0o755, 0o600, 0o444)[number])
    before = attributes(game)
    listed = entries(game)
    story = Story(game, data, seed, monkeypatch)

    for _ in range(STEPS_IN_A_STORY):
        if story.is_over():
            assert resume(game, never), story.log  # removes leftovers
            assert not story.altered, story.log
            assert attributes(game) == before, story.log
            story.attempt("pack", lambda stop: run(game, listed, should_stop=stop))
            story.check()
            continue
        name = story.random.choice(["damage", "alter", "steam", *JOBS, *JOBS])
        if name == "damage":
            story.damage()
        elif name == "alter":
            story.alter()
        elif name == "steam":
            story.steam_verify()
        else:
            story.attempt(name, lambda stop: JOBS[name](game, stop))
        story.check()

    if recover.inspect(store_dir(game)) is not State.NONE:
        with suppress(Conflict, Damaged):
            restore(game)
    if story.lost or story.altered:
        story.steam_verify()
    if recover.inspect(store_dir(game)) is not State.NONE:
        assert restore(game), story.log
    assert resume(game, never)  # nothing is left but leftovers
    assert_restored(game, story.data, before)

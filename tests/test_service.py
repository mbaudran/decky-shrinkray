"""The game list and the job queue, on a made-up Steam folder with the real engine."""

import fcntl
import json
import logging
import os
import random
import shutil
import threading
import time

import pytest
import shrinkray_events as events_module
import shrinkray_library as library_module
import shrinkray_messages as messages
import shrinkray_service as service_module
from fake_steam import FakeSteam, listed
from shrinkray_service import Service
from test_pack import Usage

from shrinkray_engine import estimate as estimate_module
from shrinkray_engine import model
from shrinkray_engine.model import (
    ChangeReason,
    Conflict,
    Damaged,
    DriveError,
    EngineError,
    NoSpace,
    OtherFolder,
    SourceChanged,
    ToolFailed,
    UndoImpossible,
)
from shrinkray_engine.recover import State, inspect
from shrinkray_engine.scan import find_games
from shrinkray_engine.store import Store, store_dir

KB = 1 << 10
MB = 1 << 20
GB = 1 << 30
GAME = 480
OTHER = 500
# Seconds. Only a test that fails waits this long.
PATIENCE = float(os.environ.get("SHRINKRAY_PATIENCE", 60))
ENGINE = ("check_files", "pack", "unpack", "resume", "undo")


def body(seed, size=MB):
    """Half noise, half zeros."""
    half = random.Random(seed).randbytes(size // 2)
    return half + b"\0" * (size - len(half))


FILES = {"a.pak": body(1), "data/b.pak": body(2), "data/c.pak": body(3, 3 * MB + 5)}


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    """No waiting, and a drive that is never full."""
    monkeypatch.setattr(service_module, "EVENT_GAP", 0)
    monkeypatch.setattr(library_module, "LOOK_DELAY", 0)
    monkeypatch.setattr(estimate_module, "SAMPLE_BLOCK", 64 * KB)
    monkeypatch.setattr(estimate_module, "WRITE_TEST", MB)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: Usage(99 * GB, 0, 99 * GB))


def wait_until(is_true, what="it"):
    end = time.monotonic() + PATIENCE
    while not is_true():
        assert time.monotonic() < end, f"{what} never happened"
        time.sleep(0.002)


class Deck:
    """A Steam folder with a service on top. A second start is a restart."""

    def __init__(self, folder, monkeypatch):
        self.folder = folder
        self.steam = FakeSteam(folder / "Steam")
        self.settings = folder / "settings" / "settings.json"
        self.events = []
        self.service = None
        self.hook = lambda step, count: None
        self.steps = []  # the engine's functions that ran, in order
        self.counts = {}
        self.paths = {}
        for name in ENGINE:
            self.watch(monkeypatch, name)

    def watch(self, monkeypatch, name):
        """Call self.hook(name, n) at the nth progress of an engine function."""
        real = getattr(service_module, name)

        def watched(*args, **options):
            self.steps.append(name)
            place = next(i for i, arg in enumerate(args) if callable(arg))
            progress = args[place]

            def follow(done, total):
                self.counts[name] = self.counts.get(name, 0) + 1
                self.hook(name, self.counts[name])
                progress(done, total)

            args = (*args[:place], follow, *args[place + 1 :])
            return real(*args, **options)

        monkeypatch.setattr(service_module, name, watched)

    def install(
        self, appid=GAME, name="Fake Game", files=FILES, library=None, **changes
    ):
        library = library or self.steam.root
        folder = library / "steamapps" / "common" / changes.get("installdir", name)
        for path, content in files.items():
            target = folder / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        (folder / "save.dat").write_bytes(b"progress")
        depot = appid + 1
        self.steam.add_list([listed(*file) for file in files.items()], depot)
        self.paths[appid] = (name, library, folder)
        self.describe(appid, depots=[(depot, 1)], **changes)

    def describe(self, appid=GAME, depots=None, **changes):
        """Write the app manifest again, as Steam does."""
        name, library, _ = self.paths[appid]
        depots = [(appid + 1, 1)] if depots is None else depots
        self.steam.add_game(appid, name, library, depots, **changes)

    def app_manifest(self, appid=GAME):
        return self.paths[appid][1] / "steamapps" / f"appmanifest_{appid}.acf"

    def start(self, **options):
        if self.service is not None:
            assert self.service.stop(PATIENCE)
        self.counts.clear()
        self.steps.clear()
        self.events.clear()
        options.setdefault("chunk_size", MB)
        options.setdefault("emit", lambda name, data: self.events.append((name, data)))
        self.service = Service(
            self.steam.root, self.settings, None, logging.getLogger("test"), **options
        )
        self.service.start()
        return self.service

    def finished(self):
        return [data for name, data in self.events if name == "job_finished"]

    def progress(self):
        return [data for name, data in self.events if name == "job_progress"]

    def outcome(self, count=1):
        """Wait until so many jobs have finished, and return the last one."""
        wait_until(lambda: len(self.finished()) >= count, "the end of the job")
        return self.finished()[count - 1]

    def do(self, call, *args):
        """Ask for a job and wait for its end."""
        before = len(self.finished())
        answer = getattr(self.service, call)(*args)
        assert answer == {"ok": True}, answer
        return self.outcome(before + 1)

    def entry(self, appid=GAME, among="games"):
        answer = self.service.list_games()
        assert answer["ok"], answer
        json.dumps(answer, ensure_ascii=False).encode()
        found = [game for game in answer[among] if game["appid"] == appid]
        assert len(found) <= 1
        return found[0] if found else None

    def state(self, appid=GAME):
        entry = self.entry(appid)
        return entry and entry["state"]

    def store(self, appid=GAME):
        return self.paths[appid][1] / "steamapps" / ".shrinkray" / str(appid)

    def assert_whole(self, appid=GAME, files=FILES):
        folder = self.paths[appid][2]
        for path, content in files.items():
            assert (folder / path).read_bytes() == content
        assert (folder / "save.dat").read_bytes() == b"progress"
        assert not self.store(appid).exists()

    def assert_packed(self, appid=GAME, files=FILES):
        folder = self.paths[appid][2]
        assert not any((folder / path).exists() for path in files)
        assert (folder / "save.dat").read_bytes() == b"progress"
        assert inspect(self.store(appid)) is State.PACKED


@pytest.fixture
def deck(tmp_path, monkeypatch):
    deck = Deck(tmp_path, monkeypatch)
    yield deck
    if deck.service is not None:
        deck.hook = lambda step, count: None
        assert deck.service.stop(PATIENCE)


@pytest.fixture
def ready(deck):
    deck.install()
    deck.start()
    return deck


@pytest.fixture
def packed(ready):
    assert ready.do("compress", GAME, "fast")["ok"]
    ready.counts.clear()
    ready.steps.clear()
    ready.events.clear()
    return ready


@pytest.fixture
def card(deck):
    """A game on a microSD card."""
    library = deck.folder / "card"
    (library / "steamapps").mkdir(parents=True)
    deck.steam.add_libraries(library)
    deck.install(library=library)
    deck.start()
    return library


# The way there and back


def test_compress_and_decompress(ready):
    assert ready.entry() == {
        "appid": GAME,
        "name": "Fake Game",
        "library": str(ready.steam.root),
        "size": 12345,
        "state": "normal",
        "unfinished": None,
        "saved_bytes": 0,
        "method": None,
        "can_compress": True,
        "can_restore": False,
        "can_resume": False,
        "can_undo": False,
        "can_delete": False,
        "can_forget": False,
        "updated": False,
        "problem": None,
        "reason": None,
        "restore_needs": None,
        "restore_seconds": None,
        "free": 99 * GB,
    }
    end = ready.do("compress", GAME, "balanced")
    assert end["ok"] and end["kind"] == "compress" and end["name"] == "Fake Game"
    assert "saved" in end["message"]
    ready.assert_packed()
    entry = ready.entry()
    size = sum(map(len, FILES.values()))
    chunks = sum(path.stat().st_size for path in ready.store().glob("*.zst"))
    assert entry["state"] == "compressed"
    assert entry["method"] == "balanced"
    assert entry["saved_bytes"] == size - chunks > 0
    assert entry["restore_needs"] > GB
    assert entry["can_restore"] and not entry["can_compress"]
    assert not entry["can_delete"]

    end = ready.do("decompress", GAME)
    assert end["ok"] and end["kind"] == "decompress"
    ready.assert_whole()
    assert ready.state() == "normal"


def test_events_of_a_job(ready):
    ready.do("compress", GAME, "fast")
    order = ["prepare", "check", "compress"]
    steps = [order.index(event["step"]) for event in ready.progress()]
    assert steps == sorted(steps)
    last = ready.progress()[-1]
    assert last["step"] == "compress"
    assert set(last) == {
        "appid",
        "name",
        "kind",
        "step",
        "done",
        "total",
        "seconds_left",
        "state",
        "paused_by",
    }
    assert last["done"] == last["total"] == sum(map(len, FILES.values()))
    assert (last["state"], last["paused_by"]) == ("working", None)
    names = [name for name, _ in ready.events]
    wait_until(lambda: ready.events[-1] == ("library_changed", {}))
    assert names.index("job_finished") > names.index("job_progress")


def test_two_requests_run_one_after_the_other(ready):
    ready.install(OTHER, "Other Game")
    active = []

    def hook(step, count):
        listed_now = ready.service.list_games()
        active.append(listed_now["job"]["appid"])
        if active[-1] == GAME:
            assert [job["appid"] for job in listed_now["queue"]] == [OTHER]
            assert ready.state(OTHER) == "queued"
            assert ready.state(GAME) == "working"

    gate = threading.Event()
    ready.hook = lambda step, count: gate.wait(PATIENCE)
    assert ready.service.compress(GAME, "fast")["ok"]
    assert ready.service.compress(OTHER, "fast")["ok"]
    wait_until(lambda: ready.service.list_games()["job"], "the first job")
    again = ready.service.compress(GAME, "fast")
    assert not again["ok"] and "working on" in again["message"]
    again = ready.service.compress(OTHER, "fast")
    assert not again["ok"] and "already in the queue" in again["message"]
    assert not ready.service.decompress(OTHER)["ok"]
    ready.hook = hook
    gate.set()
    ready.outcome(2)
    assert [end["appid"] for end in ready.finished()] == [GAME, OTHER]
    assert active == sorted(active)
    ready.assert_packed(GAME)
    ready.assert_packed(OTHER)


# Pausing


def paused(deck, by):
    def is_paused():
        job = deck.service.list_games()["job"]
        return job and (job["state"], job["paused_by"]) == ("paused", by)

    return is_paused


@pytest.mark.parametrize("step", ["check_files", "pack"])
def test_a_running_game_pauses_the_job(ready, step):
    def hook(name, count):
        if (name, count) == (step, 2):
            assert ready.service.set_running_games([OTHER]) == {"ok": True}

    ready.hook = hook
    assert ready.service.compress(GAME, "fast")["ok"]
    wait_until(paused(ready, "game"), "the pause")
    assert ready.state() == "paused"
    wait_until(lambda: ready.progress() and ready.progress()[-1]["state"] == "paused")
    counts = dict(ready.counts)
    time.sleep(0.05)
    assert ready.counts == counts and counts[step] == 2
    assert not ready.finished()
    ready.service.set_running_games([])
    assert ready.outcome()["ok"]
    ready.assert_packed()


def test_a_job_waits_before_it_begins_while_another_game_runs(ready):
    ready.service.set_running_games([OTHER])
    ready.service.compress(GAME, "fast")
    wait_until(paused(ready, "game"))
    assert ready.steps == []
    ready.service.set_running_games([])
    assert ready.outcome()["ok"]


def test_cancelling_while_paused(ready):
    """The turn-back waits for the end of the game, too."""
    ready.hook = lambda name, count: (
        ready.service.set_running_games([OTHER]) if (name, count) == ("pack", 4) else 0
    )
    ready.service.compress(GAME, "fast")
    wait_until(paused(ready, "game"))
    assert ready.service.cancel(GAME)["ok"]
    wait_until(lambda: ready.service.list_games()["job"]["step"] == "turn_back")
    assert "undo" not in ready.steps and not ready.finished()
    ready.service.set_running_games([])
    assert "Cancelled" in ready.outcome()["message"]
    ready.assert_whole()


def test_a_running_game_is_refused(packed):
    packed.service.set_running_games([GAME])
    for call in (packed.service.decompress, packed.service.delete_archive):
        answer = call(GAME)
        assert not answer["ok"] and "running" in answer["message"]
    entry = packed.entry()
    assert not entry["can_restore"] and "running" in entry["reason"]


def test_a_game_that_is_started_while_its_job_waits(ready):
    ready.service.set_running_games([OTHER])
    ready.service.compress(GAME, "fast")
    wait_until(paused(ready, "game"))
    ready.service.set_running_games([GAME])
    time.sleep(0.02)
    assert ready.steps == []
    ready.service.set_running_games([])
    assert ready.outcome()["ok"]


@pytest.mark.parametrize("bad", [None, "480", [None], ["480"], [True], 480])
def test_running_games_that_make_no_sense(ready, bad):
    assert not ready.service.set_running_games(bad)["ok"]


# Cancelling


def test_cancelling_a_queued_job(ready):
    ready.install(OTHER, "Other Game")
    gate = threading.Event()
    ready.hook = lambda step, count: gate.wait(PATIENCE)
    ready.service.compress(GAME, "fast")
    ready.service.compress(OTHER, "fast")
    assert ready.service.cancel(OTHER) == {"ok": True}
    assert ready.state(OTHER) == "normal"
    gate.set()
    ready.outcome()
    ready.assert_whole(OTHER)
    assert [end["appid"] for end in ready.finished()] == [GAME]
    assert not ready.service.cancel(OTHER)["ok"]


def cancel_everywhere(deck, request, engine_steps, check):
    """Cancel a job at each of its progress calls, until it ends before that."""
    at = 0
    while True:
        at += 1
        seen = 0
        cancelled = False

        def hook(step, count):
            nonlocal seen, cancelled
            if step in engine_steps:
                seen += 1
                if seen == at:
                    assert deck.service.cancel(GAME)["ok"]
                    assert not deck.service.cancel(GAME)["ok"]
                    cancelled = True

        deck.hook = hook
        end = deck.do(*request)
        assert end["ok"], end
        if not cancelled:
            return at - 1
        if "too late" in end["message"]:
            return at - 1  # it was the last moment
        assert "Cancelled" in end["message"]
        check()


def test_cancelling_a_compression_at_every_step(ready):
    tried = cancel_everywhere(
        ready, ("compress", GAME, "fast"), ("check_files", "pack"), ready.assert_whole
    )
    assert tried > 9
    ready.assert_packed()


def test_cancelling_a_restore_at_every_step(packed):
    tried = cancel_everywhere(
        packed, ("decompress", GAME), ("unpack",), packed.assert_packed
    )
    assert tried > 3
    packed.assert_whole()


def test_cancelling_before_the_first_look(ready, monkeypatch):
    real = service_module.candidate_files

    def cancel_first(*args):
        assert ready.service.cancel(GAME)["ok"]
        return real(*args)

    monkeypatch.setattr(service_module, "candidate_files", cancel_first)
    end = ready.do("compress", GAME, "fast")
    assert end["ok"] and "Cancelled" in end["message"]
    assert "pack" not in ready.steps
    ready.assert_whole()


def test_cancelling_a_restore_that_has_not_begun_does_not_restore(packed, monkeypatch):
    """The engine's undo would restore a finished compression."""
    packed.service.set_running_games([OTHER])
    packed.service.decompress(GAME)
    wait_until(paused(packed, "game"))
    packed.service.cancel(GAME)
    packed.service.set_running_games([])
    assert "Cancelled" in packed.outcome()["message"]
    assert packed.steps == []
    packed.assert_packed()


def test_cancelling_a_restore_just_before_its_first_step(packed, monkeypatch):
    real = packed.service._begin

    def begin(job):
        found = real(job)
        assert packed.service.cancel(GAME)["ok"]
        return found

    monkeypatch.setattr(packed.service, "_begin", begin)
    assert "still compressed" in packed.do("decompress", GAME)["message"]
    assert packed.steps == []
    packed.assert_packed()


def test_cancelling_when_the_end_is_settled(ready, monkeypatch):
    """Nobody would turn it back any more, so it may not say yes."""
    answers = []
    real = ready.service._remember_end

    def remember(*args):
        answers.append(ready.service.cancel(GAME))
        real(*args)

    monkeypatch.setattr(ready.service, "_remember_end", remember)
    assert "Cancelled" not in ready.do("compress", GAME, "fast")["message"]
    assert not answers[0]["ok"] and "too late" in answers[0]["message"]
    ready.assert_packed()


def after(monkeypatch, name, action):
    """Do something just after an engine function has done all its work."""
    real = getattr(service_module, name)

    def then(*args, **options):
        result = real(*args, **options)
        action()
        return result

    monkeypatch.setattr(service_module, name, then)


def test_cancelling_a_compression_in_its_last_moment(ready, monkeypatch):
    after(monkeypatch, "pack", lambda: ready.service.cancel(GAME))
    assert "Cancelled" in ready.do("compress", GAME, "fast")["message"]
    ready.assert_whole()


def test_cancelling_a_restore_in_its_last_moment(packed, monkeypatch):
    after(monkeypatch, "unpack", lambda: packed.service.cancel(GAME))
    end = packed.do("decompress", GAME)
    assert end["ok"] and "too late" in end["message"]
    packed.assert_whole()


def test_a_turn_back_cannot_be_cancelled(ready):
    answers = []

    def hook(step, count):
        if (step, count) == ("pack", 3):
            answers.append(ready.service.cancel(GAME))
        if (step, count) == ("undo", 1):
            answers.append(ready.service.cancel(GAME))
            answers.append(ready.service.list_games()["job"]["step"])

    ready.hook = hook
    ready.do("compress", GAME, "fast")
    assert answers[0]["ok"] and not answers[1]["ok"]
    assert "turning back" in answers[1]["message"]
    assert answers[2] == "turn_back"


# Stopping the plugin, and what comes after


def stop_at(deck, step, count):
    """Have Decky stop the plugin at a progress call. It then starts again."""

    def hook(name, number):
        if (name, number) == (step, count):
            deck.service.request_stop()

    deck.hook = hook


@pytest.mark.parametrize("way_on", ["resume", "undo"])
@pytest.mark.parametrize("job", ["compress", "decompress"])
def test_stopping_the_plugin_at_every_step(ready, job, way_on):
    asked = ("compress", GAME, "fast") if job == "compress" else ("decompress", GAME)
    step = "pack" if job == "compress" else "unpack"
    interrupted = 0
    for count in range(1, 100):
        if job == "decompress" and ready.state() == "normal":
            ready.do("compress", GAME, "fast")
        ready.counts.clear()
        ready.events.clear()
        stop_at(ready, step, count)
        assert getattr(ready.service, asked[0])(*asked[1:])["ok"]
        wait_until(lambda: ready.service.stopped or ready.finished())
        if not ready.service.stopped:
            break
        assert ready.finished() == []
        ready.hook = lambda name, number: None
        ready.start()
        entry = ready.entry()
        assert ready.service.list_games()["job"] is None
        assert ready.steps == []
        if entry["state"] != "interrupted":
            # Before the first change, or just after the last one.
            if job == "compress" and entry["state"] == "compressed":
                ready.do("decompress", GAME)
            continue
        interrupted += 1
        assert entry["unfinished"] == ("compress" if job == "compress" else "restore")
        assert entry["can_resume"] and entry["can_undo"]
        assert not entry["can_delete"] and "Nothing is lost" in entry["reason"]
        assert ready.do(way_on, GAME)["ok"]
        if (job == "compress") == (way_on == "resume"):
            ready.assert_packed()
            ready.do("decompress", GAME)
        else:
            ready.assert_whole()
        ready.assert_whole()
        ready.events.clear()
    assert interrupted >= 3


def test_stopping_during_the_check(ready):
    stop_at(ready, "check_files", 2)
    ready.service.compress(GAME, "fast")
    wait_until(lambda: ready.service.stopped)
    ready.start()
    ready.assert_whole()
    assert ready.state() == "normal"


def test_stopping_during_a_turn_back(ready):
    def hook(name, count):
        if (name, count) == ("pack", 6):
            ready.service.cancel(GAME)
        if (name, count) == ("undo", 1):
            ready.service.request_stop()

    ready.hook = hook
    ready.service.compress(GAME, "fast")
    wait_until(lambda: ready.service.stopped)
    ready.hook = lambda name, count: None
    ready.start()
    entry = ready.entry()
    assert (entry["state"], entry["unfinished"]) == ("interrupted", "restore")
    assert ready.do("resume", GAME)["ok"]
    ready.assert_whole()


def test_stopping_while_paused_and_with_a_queue(ready):
    ready.install(OTHER, "Other Game")
    ready.service.set_running_games([1])
    ready.service.compress(GAME, "fast")
    ready.service.compress(OTHER, "fast")
    wait_until(paused(ready, "game"))
    assert ready.service.stop(PATIENCE)
    assert not ready.service.compress(GAME, "fast")["ok"]
    ready.start()
    answer = ready.service.list_games()
    assert answer["job"] is None and answer["queue"] == []


def test_trash_is_cleaned_at_the_start(deck):
    deck.install()
    trash = deck.store().parent / f"{GAME}.trash-{'0' * 16}"
    trash.mkdir(parents=True)
    (trash / "00000.zst").write_bytes(b"x")
    deck.start()
    wait_until(lambda: not trash.exists(), "the cleaning")


@pytest.mark.parametrize("way_on", ["resume", "undo"])
def test_an_undo_cannot_be_cancelled_and_a_resume_can(ready, way_on):
    stop_at(ready, "pack", 6)
    ready.service.compress(GAME, "fast")
    wait_until(lambda: ready.service.stopped)
    ready.start()
    answers = []
    ready.hook = lambda name, count: (
        answers.append(ready.service.cancel(GAME)) if not answers else None
    )
    end = ready.do(way_on, GAME)
    assert end["ok"] and answers[0]["ok"] == (way_on == "resume")
    ready.assert_whole()


# Refusals


@pytest.mark.parametrize(
    ("call", "args", "words"),
    [
        ("compress", (GAME, "best"), "method"),
        ("compress", (GAME, None), "method"),
        ("compress", (GAME, ["fast"]), "method"),
        ("compress", ("480", "fast"), "game"),
        ("compress", (True, "fast"), "game"),
        ("compress", (999, "fast"), "installed"),
        ("decompress", (999,), "installed"),
        ("decompress", (GAME,), "not compressed"),
        ("resume", (GAME,), "nothing to continue"),
        ("undo", (GAME,), "nothing to continue"),
        ("delete_archive", (GAME,), "no compressed files"),
        ("cancel", (GAME,), "not working"),
        ("get_estimates", (999,), "installed"),
        ("save_update_mode", (GAME, "x"), "setting"),
        ("save_update_mode", (GAME, True), "setting"),
    ],
)
def test_refusals(ready, call, args, words):
    answer = getattr(ready.service, call)(*args)
    assert answer["ok"] is False and words in answer["message"]
    assert not ready.finished() and ready.steps == []


def test_refusals_for_a_compressed_game(packed):
    for call, *args in (
        ("compress", GAME, "fast"),
        ("resume", GAME),
        ("undo", GAME),
        ("delete_archive", GAME),
        ("get_estimates", GAME),
    ):
        answer = getattr(packed.service, call)(*args)
        assert answer["ok"] is False and answer["message"], call
    packed.assert_packed()


@pytest.mark.parametrize("flags", [0, 2, 6, 1026, 4 | 0x100, 4 | 0x40])
def test_compressing_needs_a_game_with_nothing_to_do(ready, flags):
    ready.describe(StateFlags=flags)
    answer = ready.service.compress(GAME, "fast")
    assert not answer["ok"] and "Steam" in answer["message"]
    entry = ready.entry()
    assert not entry["can_compress"] and entry["reason"] == answer["message"]


@pytest.mark.parametrize(
    ("flags", "is_refused"),
    [
        (4, False),
        (6, False),
        (0, False),
        *((4 | bit, True) for bit in (0x100, 0x400, 0x800, 0x10000, 0x20000)),
        *((4 | bit, True) for bit in (0x80000, 0x100000, 0x200000, 0x400000)),
    ],
)
def test_restoring_is_only_refused_while_steam_is_busy(packed, flags, is_refused):
    packed.describe(StateFlags=flags)
    assert packed.entry()["can_restore"] is not is_refused
    if is_refused:
        assert "Steam is working" in packed.service.decompress(GAME)["message"]
    else:
        assert packed.do("decompress", GAME)["ok"]


def test_what_is_allowed_is_checked_again_when_the_job_starts(ready):
    ready.install(OTHER, "Other Game")
    gate = threading.Event()
    ready.hook = lambda step, count: gate.wait(PATIENCE)
    ready.service.compress(OTHER, "fast")
    ready.service.compress(GAME, "fast")
    ready.describe(StateFlags=1026)
    gate.set()
    end = ready.outcome(2)
    assert end["appid"] == GAME and not end["ok"] and "Steam" in end["message"]
    ready.assert_whole()


def test_a_shared_install_folder(ready):
    ready.install(OTHER, "Second Game", installdir="Fake Game")
    for appid, other in ((GAME, "Second Game"), (OTHER, "Fake Game")):
        answer = ready.service.compress(appid, "fast")
        assert not answer["ok"] and other in answer["message"]
        assert not ready.entry(appid)["can_compress"]


def test_a_folder_that_became_shared_can_be_restored(packed):
    packed.install(OTHER, "Second Game", {}, installdir="Fake Game")
    assert packed.do("decompress", GAME)["ok"]
    packed.assert_whole()


def test_a_game_without_anything_to_compress(ready):
    ready.describe(depots=[(481, 9), (482, 9)])
    end = ready.do("compress", GAME, "fast")
    assert not end["ok"] and "nothing" in end["message"]
    ready.assert_whole()


def test_too_little_room_is_found_before_the_check(ready, monkeypatch):
    monkeypatch.setattr(shutil, "disk_usage", lambda path: Usage(GB, 0, MB - 1))
    end = ready.do("compress", GAME, "fast")
    assert not end["ok"] and "free space" in end["message"]
    assert ready.steps == []


def test_a_missing_tool_is_found_before_the_check(ready, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    end = ready.do("compress", GAME, "fast")
    assert not end["ok"] and "lz4" in end["message"]
    assert ready.steps == []


def test_another_worker_is_busy_with_the_game(packed):
    """Such as restore.sh."""
    with Store(packed.store()).lock():
        end = packed.do("decompress", GAME)
    assert not end["ok"] and "already working" in end["message"]
    packed.assert_packed()


def test_cancelling_never_touches_what_another_worker_made(ready, monkeypatch):
    """The turn-back of a compression that never began would restore it."""
    real = service_module.pack

    def beaten(game, files, *args, **options):
        real(game, files, *args, **options)
        ready.service.cancel(GAME)
        raise model.AlreadyPacked("another worker was first")

    monkeypatch.setattr(service_module, "pack", beaten)
    end = ready.do("compress", GAME, "fast")
    assert not end["ok"] and "undo" not in ready.steps
    ready.assert_packed()


# Steam changes the game


@pytest.fixture
def always_look(monkeypatch):
    monkeypatch.setattr(service_module, "STEAM_LOOK", 0)


@pytest.mark.parametrize("change", ["flags", "depots"])
@pytest.mark.parametrize("job", ["compress", "decompress"])
def test_an_update_that_begins_during_a_job(ready, always_look, job, change):
    if job == "decompress":
        ready.do("compress", GAME, "fast")
        ready.counts.clear()

    def hook(step, count):
        if (step, count) == ("pack" if job == "compress" else "unpack", 2):
            if change == "flags":
                ready.describe(StateFlags=4 | 0x100)
            else:
                ready.describe(depots=[(481, 2)])

    ready.hook = hook
    end = ready.do(job, GAME, *(["fast"] if job == "compress" else []))
    assert not end["ok"] and "Steam" in end["message"]
    assert "Nothing is lost" in end["message"]
    assert "undo" not in ready.steps
    entry = ready.entry()
    assert entry["state"] == "interrupted"
    assert "Steam" in entry["reason"]
    ready.hook = lambda step, count: None
    ready.describe()
    ready.start()
    assert "Steam" in ready.entry()["reason"]
    assert ready.do("undo" if job == "compress" else "resume", GAME)["ok"]
    ready.assert_whole()


def test_an_update_that_begins_during_a_pause(ready, always_look, monkeypatch):
    monkeypatch.setattr(service_module, "STEAM_LOOK", 0.01)
    ready.hook = lambda name, count: (
        ready.service.set_running_games([OTHER]) if (name, count) == ("pack", 4) else 0
    )
    ready.service.compress(GAME, "fast")
    wait_until(paused(ready, "game"))
    ready.describe(StateFlags=1026)
    assert not ready.outcome()["ok"]


def test_an_update_that_came_and_went_during_the_check(ready, monkeypatch):
    after(monkeypatch, "check_files", lambda: ready.describe(depots=[(481, 2)]))
    end = ready.do("compress", GAME, "fast")
    assert not end["ok"] and "Steam" in end["message"]
    assert "pack" not in ready.steps
    ready.assert_whole()


def test_an_app_manifest_that_is_being_written_does_not_stop_a_job(ready, always_look):
    text = ready.app_manifest().read_text()

    def hook(step, count):
        if step == "pack":
            ready.app_manifest().write_text(text if count % 2 else text[:50])

    ready.hook = hook
    assert ready.do("compress", GAME, "fast")["ok"]


def test_a_game_that_is_uninstalled_during_a_job(ready, always_look):
    ready.hook = lambda step, count: (
        ready.app_manifest().unlink() if (step, count) == ("pack", 6) else None
    )
    end = ready.do("compress", GAME, "fast")
    assert not end["ok"] and "uninstalled" in end["message"]
    assert ready.entry(among="leftovers")["can_delete"]


def test_cancelling_does_not_go_on_during_an_update(ready, always_look):
    def hook(step, count):
        if (step, count) == ("pack", 4):
            ready.service.cancel(GAME)
            ready.describe(StateFlags=4 | 0x100)

    ready.hook = hook
    end = ready.do("compress", GAME, "fast")
    assert not end["ok"] and "Steam" in end["message"]
    assert ready.state() == "interrupted"


def test_a_turn_back_looks_at_steam_before_it_begins(ready):
    def hook(step, count):
        if (step, count) == ("pack", 6):
            ready.describe(StateFlags=4 | 0x100)
            ready.service.cancel(GAME)

    ready.hook = hook
    end = ready.do("compress", GAME, "fast")
    assert not end["ok"] and "Steam" in end["message"]
    assert "undo" not in ready.steps


def test_a_compressed_game_that_steam_updated(packed):
    packed.describe(depots=[(481, 2)])
    entry = packed.entry()
    assert entry["state"] == "compressed" and entry["updated"]
    assert entry["can_restore"] and entry["can_delete"]
    answer = packed.service.decompress(GAME)
    assert (answer["ok"], answer["choice"]) == (False, "updated")
    assert answer["message"] == entry["reason"]
    for words in ("Verify integrity", "Delete", "older version"):
        assert words in answer["message"]
    packed.assert_packed()
    packed.start()
    assert packed.entry()["updated"]

    end = packed.do("decompress", GAME, True)
    assert end["ok"] and "Verify integrity" in end["message"]
    packed.assert_whole()
    assert not packed.entry()["updated"]


def test_deleting_the_archive_of_an_updated_game(packed):
    packed.describe(depots=[(481, 2)])
    answer = packed.service.delete_archive(GAME)
    assert answer["ok"] and "Verify integrity" in answer["message"]
    assert not packed.store().exists()
    assert packed.state() == "normal"


def test_an_unfinished_compression_that_steam_updated(ready):
    stop_at(ready, "pack", 6)
    ready.service.compress(GAME, "fast")
    wait_until(lambda: ready.service.stopped)
    ready.describe(depots=[(481, 2)])
    ready.start()
    entry = ready.entry()
    assert entry["updated"] and entry["can_undo"] and not entry["can_resume"]
    assert not ready.service.resume(GAME)["ok"]
    assert ready.service.undo(GAME)["choice"] == "updated"
    assert ready.do("undo", GAME, True)["ok"]
    ready.assert_whole()


def test_a_game_that_is_updated_while_its_restore_is_queued(packed):
    packed.service.set_running_games([OTHER])
    packed.install(OTHER, "Other Game")
    packed.service.set_running_games([1])
    packed.service.compress(OTHER, "fast")
    packed.service.decompress(GAME)
    packed.describe(depots=[(481, 2)])
    packed.service.set_running_games([])
    assert not packed.outcome(2)["ok"]
    packed.assert_packed()


# Leftovers and deleting


def test_an_uninstalled_game_becomes_a_leftover(packed):
    packed.app_manifest().unlink()
    assert packed.entry() is None
    entry = packed.entry(among="leftovers")
    assert (entry["state"], entry["name"]) == ("leftover", "Fake Game")
    assert entry["can_delete"] and not entry["can_restore"]
    assert not packed.service.decompress(GAME)["ok"]
    assert packed.service.delete_archive(GAME)["ok"]
    assert not packed.store().exists()
    assert packed.entry(among="leftovers") is None
    assert packed.entry() is None


@pytest.mark.parametrize("length", [0, 40, -3])
def test_a_half_written_app_manifest_makes_no_leftover(packed, length):
    text = packed.app_manifest().read_text()
    packed.app_manifest().write_text(text[:length])
    assert packed.entry(among="leftovers") is None
    entry = packed.entry()
    assert entry["state"] == "compressed" and entry["name"] == "Fake Game"
    assert not entry["can_restore"] and not entry["can_delete"]
    assert not packed.service.delete_archive(GAME)["ok"]
    assert not packed.service.decompress(GAME)["ok"]
    packed.app_manifest().write_text(text)
    assert packed.entry()["can_restore"]


@pytest.mark.parametrize("gone_at", [1, 2])
def test_an_app_manifest_that_is_replaced_makes_no_leftover(
    packed, monkeypatch, gone_at
):
    """Steam may delete the old one just before it writes the new one."""
    real = library_module.scan_library
    looks = []

    def scan(library):
        looks.append(library)
        aside = packed.app_manifest().with_name("aside")
        if len(looks) == gone_at:
            packed.app_manifest().rename(aside)
        try:
            return real(library)
        finally:
            if aside.exists():
                aside.rename(packed.app_manifest())

    monkeypatch.setattr(library_module, "scan_library", scan)
    assert packed.entry(among="leftovers") is None
    assert packed.entry()["state"] == "compressed"


def test_an_app_manifest_seen_by_any_look_makes_no_leftover(packed, monkeypatch):
    real = library_module.scan_library
    looks = []

    def scan(library):
        looks.append(library)
        packed.app_manifest().write_text('"AppSt')
        if len(looks) == library_module.LOOKS:
            packed.app_manifest().unlink()
        return real(library)

    monkeypatch.setattr(library_module, "scan_library", scan)
    assert packed.entry(among="leftovers") is None


def test_a_folder_that_cannot_be_read_makes_no_leftover(packed, monkeypatch):
    def refuse(library):
        raise DriveError("bad")

    monkeypatch.setattr(library_module, "scan_library", refuse)
    assert packed.entry(among="leftovers") is None
    assert packed.state() == "unavailable"
    assert not packed.service.delete_archive(GAME)["ok"]


def test_an_old_problem_is_forgotten_when_a_job_begins(packed):
    """Or a delete would be allowed long after it was solved."""
    flip(packed.store() / "00001.lz4")
    packed.do("decompress", GAME)
    assert packed.entry()["can_delete"]
    stop_at(packed, "resume", 1)
    packed.service.resume(GAME)
    wait_until(lambda: packed.service.stopped)
    packed.start()
    entry = packed.entry()
    assert entry["state"] == "interrupted" and entry["problem"] is None
    assert not entry["can_delete"]


def flip(path):
    data = bytearray(path.read_bytes())
    data[len(data) // 4] ^= 255
    path.write_bytes(data)


def test_a_conflict(packed):
    target = packed.paths[GAME][2] / "a.pak"
    target.write_bytes(b"newer")
    end = packed.do("decompress", GAME)
    assert not end["ok"] and "a.pak" in end["message"]
    entry = packed.entry()
    assert entry["state"] == "compressed" and entry["problem"] == "conflict"
    assert entry["can_delete"] and entry["can_restore"]
    packed.start()
    assert packed.entry()["can_delete"]
    assert packed.service.delete_archive(GAME)["ok"]
    assert target.read_bytes() == b"newer"
    assert packed.entry()["problem"] is None


def test_a_conflict_that_was_solved(packed):
    target = packed.paths[GAME][2] / "a.pak"
    target.write_bytes(b"newer")
    packed.do("decompress", GAME)
    target.unlink()
    assert packed.do("decompress", GAME)["ok"]
    packed.assert_whole()
    assert packed.entry()["problem"] is None


def test_a_damaged_archive(packed):
    flip(packed.store() / "00001.lz4")
    end = packed.do("decompress", GAME)
    assert not end["ok"] and "data/b.pak" in end["message"]
    entry = packed.entry()
    assert entry["state"] == "damaged" and entry["problem"] == "damaged"
    assert entry["can_resume"] and entry["can_delete"]
    # Steam brings the file back.
    (packed.paths[GAME][2] / "data/b.pak").write_bytes(FILES["data/b.pak"])
    assert packed.do("resume", GAME)["ok"]
    packed.assert_whole()


def test_damaged_notes(packed):
    (packed.store() / "manifest.json").write_text("{")
    entry = packed.entry()
    assert entry["state"] == "damaged" and entry["can_delete"]
    assert not entry["can_restore"] and not entry["can_resume"]
    assert not packed.service.decompress(GAME)["ok"]
    assert packed.service.delete_archive(GAME)["ok"]
    assert packed.state() == "normal"


def test_a_restore_that_keeps_a_file_cannot_be_undone(packed):
    """It has to say so, and that it can be finished."""
    flip(packed.store() / "00001.lz4")
    packed.do("decompress", GAME)
    (packed.store() / "00001.lz4").unlink()
    (packed.paths[GAME][2] / "data/b.pak").write_bytes(b"another")
    packed.hook = lambda step, count: packed.service.cancel(GAME)
    end = packed.do("resume", GAME)
    packed.hook = lambda step, count: None
    if not end["ok"]:
        assert "Continue" in end["message"]
        end = packed.do("resume", GAME)
    assert end["ok"]


# Drives


def test_a_library_that_goes_away_and_comes_back(deck, card):
    assert deck.do("compress", GAME, "fast")["ok"]
    away = card.with_name("away")
    card.rename(away)
    entry = deck.entry()
    assert (entry["state"], entry["name"]) == ("unavailable", "Fake Game")
    assert not entry["can_delete"] and "drive" in entry["reason"]
    assert not deck.service.decompress(GAME)["ok"]
    assert not deck.service.delete_archive(GAME)["ok"]
    deck.start()
    assert deck.state() == "unavailable"
    away.rename(card)
    assert deck.state() == "compressed"
    assert deck.do("decompress", GAME)["ok"]
    deck.assert_whole()


def test_a_library_that_goes_away_during_a_job(deck, card):
    away = card.with_name("away")
    deck.hook = lambda step, count: (
        card.rename(away) if (step, count) == ("pack", 6) else None
    )
    end = deck.do("compress", GAME, "fast")
    assert not end["ok"] and "drive" in end["message"]
    assert deck.state() == "unavailable"
    away.rename(card)
    assert deck.state() == "interrupted"
    assert deck.do("undo", GAME)["ok"]
    deck.assert_whole()


def test_another_card_in_the_same_place(deck, card):
    """Both cards may be mounted under one name. Nothing is forgotten."""
    deck.do("compress", GAME, "fast")
    away = card.with_name("away")
    card.rename(away)
    (card / "steamapps").mkdir(parents=True)
    assert deck.state() == "unavailable"
    assert deck.entry(among="leftovers") is None
    shutil.rmtree(card)
    away.rename(card)
    assert deck.state() == "compressed"


def test_a_game_that_is_installed_elsewhere_while_its_card_is_away(deck, card):
    deck.do("compress", GAME, "fast")
    away = card.with_name("away")
    card.rename(away)
    deck.steam.add_game(GAME, depots=[(481, 5)])
    entry = deck.entry()
    assert entry["state"] == "normal" and not entry["updated"]
    (deck.steam.root / "steamapps" / f"appmanifest_{GAME}.acf").unlink()
    away.rename(card)
    deck.describe(depots=[(481, 2)])
    assert deck.entry()["updated"]


def test_a_list_that_is_made_as_a_job_begins(ready, monkeypatch):
    """There is no archive yet, but what the job has noted must stay."""
    real = service_module.pack

    def listed_first(*args, **options):
        assert ready.state() == "working"
        return real(*args, **options)

    monkeypatch.setattr(service_module, "pack", listed_first)
    ready.do("compress", GAME, "fast")
    ready.describe(depots=[(481, 2)])
    assert ready.entry()["updated"]


def test_a_card_that_is_mounted_elsewhere(deck, card):
    deck.do("compress", GAME, "fast")
    moved = card.with_name("moved")
    card.rename(moved)
    deck.steam.add_libraries(moved)
    deck.paths[GAME] = ("Fake Game", moved, moved / "steamapps/common/Fake Game")
    entry = deck.entry()
    assert entry["state"] == "compressed" and not entry["updated"]
    deck.describe(depots=[(481, 2)])
    assert deck.entry()["updated"]


def test_a_library_list_that_is_half_written(deck, card):
    deck.do("compress", GAME, "fast")
    (deck.steam.root / "steamapps" / "libraryfolders.vdf").write_text('"libr')
    assert deck.state() == "compressed"


def test_a_game_that_was_restored_without_the_plugin(packed):
    from shrinkray_engine.unpack import unpack

    game = find_games(packed.steam.root)[0]
    assert unpack(game, None, lambda done, total: None, lambda: False)
    assert packed.state() == "normal"
    # It could be another card at this place, so its notes stay.
    [old] = json.loads(packed.settings.read_text())["games"]
    assert packed.do("compress", GAME, "fast")["ok"]
    assert packed.do("decompress", GAME)["ok"]
    assert json.loads(packed.settings.read_text())["games"] == [old]


def test_no_steam_at_all(tmp_path, deck):
    shutil.rmtree(deck.steam.root)
    deck.start()
    answer = deck.service.list_games()
    assert answer["ok"] and answer["games"] == answer["leftovers"] == []


# Settings


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "{",
        "[]",
        "null",
        '{"games": 7, "update_modes": "x"}',
        '{"games": [7, {}], "update_modes": {"480": "x"}}',
        '{"games": [{"appid": 480, "name": "x", "library": "/x"}]}',
        '{"games": [{"id": "ID", "appid": 480, "name": 7, "library": []}]}',
        '{"games": [{"id": "ID", "appid": 480, "name": "x", "library": "/x\\u0000"}]}',
        '{"games": [{"id": "ID", "appid": 480, "name": "x", "library": "/x", '
        '"depots": [[1]]}]}',
        '{"games": [{"id": "ID", "appid": 480, "name": "x", "library": "/x", '
        '"depots": null, "problem": null, "restore_seconds": NaN}]}',
        "\udcff",
    ],
)
def test_damaged_settings_never_block_a_restore(packed, text):
    assert packed.service.stop(PATIENCE)
    if text is None:
        packed.settings.unlink()
    else:
        text = text.replace("ID", "a" * 32)
        packed.settings.write_text(text, errors="surrogateescape")
    packed.start()
    entry = packed.entry()
    assert entry["state"] == "compressed" and entry["can_restore"]
    assert not entry["updated"]
    end = packed.do("decompress", GAME)
    # Nobody knows whether Steam updated it meanwhile.
    assert end["ok"] and "Verify integrity" in end["message"]
    packed.assert_whole()


def test_one_bad_part_of_the_settings_does_not_take_the_rest(packed):
    assert packed.service.save_update_mode(GAME, 2)["ok"]
    assert packed.service.stop(PATIENCE)
    settings = json.loads(packed.settings.read_text())
    settings["games"].append("bad")
    packed.settings.write_text(json.dumps(settings))
    packed.start()
    assert packed.service.get_update_mode(GAME)["mode"] == 2
    packed.describe(depots=[(481, 2)])
    assert packed.entry()["updated"]


def test_a_mode_that_cannot_be_written(ready):
    ready.settings.parent.write_bytes(b"in the way")
    assert not ready.service.save_update_mode(GAME, 1)["ok"]
    assert ready.service.get_update_mode(GAME)["mode"] is None


def test_settings_are_replaced_in_one_step(ready, monkeypatch):
    order = []
    real_sync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (order.append("sync"), real_sync(fd)))
    monkeypatch.setattr(
        os, "replace", lambda *names: (order.append("replace"), real_replace(*names))
    )
    ready.service.save_update_mode(GAME, 1)
    assert order == ["sync", "replace", "sync"]
    assert os.listdir(ready.settings.parent) == ["settings.json"]


def test_the_update_mode(ready):
    service = ready.service
    assert service.get_update_mode(GAME) == {"ok": True, "mode": None}
    assert service.save_update_mode(GAME, 0) == {"ok": True, "mode": 0}
    # A second save would store what the plugin itself has set.
    assert service.save_update_mode(GAME, 1) == {"ok": True, "mode": 0}
    ready.start()
    ready.do("compress", GAME, "fast")
    ready.do("decompress", GAME)
    assert ready.service.get_update_mode(GAME)["mode"] == 0
    assert ready.service.clear_update_mode(GAME) == {"ok": True}
    assert ready.service.clear_update_mode(GAME) == {"ok": True}
    assert ready.service.get_update_mode(GAME)["mode"] is None


# Estimates


def test_estimates(ready):
    ready.describe(depots=[(481, 1), (482, 1)], SizeOnDisk=3 * MB)
    answer = ready.service.get_estimates(GAME)
    assert answer["ok"] and answer["worth_it"] is True
    assert answer["missing_lists"] == 1
    assert answer["free"] == 99 * GB
    assert answer["total"] == sum(map(len, FILES.values()))
    assert [each["method"] for each in answer["estimates"]] == [
        "fast",
        "balanced",
        "strong",
        "maximum",
    ]
    for each in answer["estimates"]:
        assert each["label"] and each["saved_bytes"] > 0
        assert each["compress_seconds"] >= 1 and each["restore_seconds"] >= 1
        assert each["restore_needs"] > each["saved_bytes"] + GB
    ready.assert_whole()


def test_an_estimate_tells_how_much_room_to_ask_for(ready, monkeypatch):
    asked = []
    real = service_module.pack

    def noting(*args, **options):
        asked.append(options["expected_ratio"])
        return real(*args, **options)

    monkeypatch.setattr(service_module, "pack", noting)
    answer = ready.service.get_estimates(GAME)
    saved = answer["estimates"][0]["saved_bytes"] / answer["total"]
    ready.do("compress", GAME, "fast")
    assert 1 - saved < asked[0] < 1
    ready.do("decompress", GAME)
    ready.describe(depots=[(481, 1), (482, 1)])  # another version of the game
    ready.do("compress", GAME, "fast")
    assert asked[1] == 1


def test_an_entry_tells_how_long_the_restore_takes(ready):
    [each] = [
        each
        for each in ready.service.get_estimates(GAME)["estimates"]
        if each["method"] == "balanced"
    ]
    assert ready.entry()["restore_seconds"] is None
    ready.do("compress", GAME, "balanced")
    assert ready.entry()["restore_seconds"] == each["restore_seconds"] >= 1
    ready.start()
    assert ready.entry()["restore_seconds"] == each["restore_seconds"]
    # Of an interrupted restore, nobody knows how much is left.
    stop_at(ready, "unpack", 3)
    ready.service.decompress(GAME)
    wait_until(lambda: ready.service.stopped)
    ready.start()
    entry = ready.entry()
    assert entry["state"] == "interrupted" and entry["restore_seconds"] is None


@pytest.mark.parametrize("is_old", [False, True])
def test_a_time_that_nobody_knows(ready, is_old):
    if is_old:
        ready.service.get_estimates(GAME)
        ready.describe(depots=[(481, 1), (482, 1)])  # another version of the game
    ready.do("compress", GAME, "fast")
    entry = ready.entry()
    assert entry["state"] == "compressed" and entry["restore_seconds"] is None


def slow_estimate(monkeypatch):
    """An estimate that is followed until it is stopped or let go."""
    started, go_on = threading.Event(), threading.Event()

    def estimate(game, files, bin_dir, progress, should_stop, *rest):
        started.set()
        while not go_on.is_set():
            progress(1, 2)
            if should_stop():
                return None
            time.sleep(0.001)
        return []

    monkeypatch.setattr(service_module, "estimate", estimate)
    return started, go_on


def in_thread(call, *args):
    answers = []
    thread = threading.Thread(target=lambda: answers.append(call(*args)))
    thread.start()

    def answer():
        thread.join(PATIENCE)
        return answers[0]

    return answer


def test_an_estimate_pauses_the_job(ready, monkeypatch):
    ready.install(OTHER, "Other Game")
    started, go_on = slow_estimate(monkeypatch)
    waiting = []

    def hook(step, count):
        if (step, count) == ("pack", 2):
            waiting.append(in_thread(ready.service.get_estimates, OTHER))
            started.wait(PATIENCE)

    ready.hook = hook
    ready.service.compress(GAME, "fast")
    wait_until(paused(ready, "estimate"), "the pause")
    own = ready.service.get_estimates(GAME)
    assert not own["ok"]
    assert not ready.finished()
    go_on.set()
    assert waiting[0]()["ok"]
    assert ready.outcome()["ok"]


def test_a_job_waits_for_the_estimate_of_its_own_game(ready, monkeypatch):
    """Both would want the game's lock."""
    started, go_on = slow_estimate(monkeypatch)
    answer = in_thread(ready.service.get_estimates, GAME)
    started.wait(PATIENCE)
    assert ready.service.compress(GAME, "fast")["ok"]
    time.sleep(0.02)
    assert ready.steps == []
    go_on.set()
    assert answer()["ok"] and ready.outcome()["ok"]


def test_cancelling_estimates(ready, monkeypatch):
    started, _ = slow_estimate(monkeypatch)
    answer = in_thread(ready.service.get_estimates, GAME)
    started.wait(PATIENCE)
    assert ready.service.cancel_estimates() == {"ok": True}
    assert answer()["ok"] is False
    assert ready.service.cancel_estimates() == {"ok": True}


def test_the_latest_estimate_replaces_the_one_before(ready, monkeypatch):
    ready.install(OTHER, "Other Game")
    started, go_on = slow_estimate(monkeypatch)
    first = in_thread(ready.service.get_estimates, GAME)
    started.wait(PATIENCE)
    second = in_thread(ready.service.get_estimates, OTHER)
    assert first()["ok"] is False
    go_on.set()
    assert second()["ok"]


def test_stopping_the_plugin_ends_an_estimate(ready, monkeypatch):
    started, _ = slow_estimate(monkeypatch)
    answer = in_thread(ready.service.get_estimates, GAME)
    started.wait(PATIENCE)
    ready.service.request_stop()
    assert answer()["ok"] is False


# Errors and messages


def test_an_unexpected_error_does_not_end_the_worker(ready, monkeypatch, caplog):
    real = service_module.pack

    def broken(*args, **options):
        raise ZeroDivisionError("a mistake")

    monkeypatch.setattr(service_module, "pack", broken)
    end = ready.do("compress", GAME, "fast")
    assert (end["ok"], end["message"]) == (False, messages.UNEXPECTED)
    assert "ZeroDivisionError" in caplog.text and "Traceback" in caplog.text
    monkeypatch.setattr(service_module, "pack", real)
    assert ready.do("compress", GAME, "fast")["ok"]


def test_an_unexpected_error_in_the_middle_of_a_job(ready):
    def hook(step, count):
        if (step, count) == ("pack", 6):
            raise ZeroDivisionError("a mistake")

    ready.hook = hook
    assert ready.do("compress", GAME, "fast")["message"] == messages.UNEXPECTED
    entry = ready.entry()
    assert entry["state"] == "interrupted" and "choose Continue" in entry["reason"]
    ready.hook = lambda step, count: None
    assert ready.do("undo", GAME)["ok"]
    ready.assert_whole()


def test_proton_with_the_remains_of_a_store(packed):
    """It is neither a game nor a leftover."""
    packed.steam.add_game(GAME, "Proton 9.0", installdir="Proton 9.0")
    assert packed.entry() is None or packed.state() == "unavailable"
    assert packed.entry(among="leftovers") is None


def test_a_drive_that_fills_up_during_a_job(ready):
    def hook(step, count):
        if (step, count) == ("pack", 6):
            raise NoSpace()

    ready.hook = hook
    end = ready.do("compress", GAME, "fast")
    assert "free space" in end["message"] and "Nothing is lost" in end["message"]
    assert ready.entry()["reason"] == end["message"]
    ready.hook = lambda step, count: None
    assert ready.do("resume", GAME)["ok"]
    ready.assert_packed()


def test_an_unexpected_error_in_a_call_is_an_answer(ready, monkeypatch, caplog):
    def broken(*args):
        raise ZeroDivisionError("a mistake")

    monkeypatch.setattr(ready.service, "_survey", broken)
    answer = {"ok": False, "message": messages.UNEXPECTED}
    assert ready.service.list_games() == answer
    assert ready.service.compress(GAME, "fast") == answer
    assert "Traceback" in caplog.text


def test_names_that_are_not_text_can_be_sent(deck):
    """Decky encodes every answer as UTF-8, and would never send this one."""
    deck.install(name="Caf\udce9", installdir="Cafe")
    deck.start()
    assert deck.entry()["name"] == "Caf?"
    assert deck.do("compress", GAME, "fast")["ok"]
    assert deck.do("decompress", GAME)["ok"]
    json.dumps(deck.events, ensure_ascii=False).encode()
    deck.assert_whole()


def every_error(kind=EngineError):
    for each in kind.__subclasses__():
        if each.__module__ == "shrinkray_engine.model":
            yield each
        yield from every_error(each)


SPECIAL = {
    ToolFailed: [ToolFailed("x", 1), ToolFailed("x", -9)],
    SourceChanged: [SourceChanged("a.pak", reason) for reason in ChangeReason],
    NoSpace: [NoSpace(), NoSpace(5 * GB, GB)],
    Conflict: [Conflict(["a.pak"]), Conflict([f"{n}.pak" for n in range(50)])],
    UndoImpossible: [UndoImpossible(["a.pak"])],
    OtherFolder: [OtherFolder(GAME, "Old", "New")],
    Damaged: [
        Damaged("0"),
        Damaged("0", ["0"], ["a.pak"]),
        Damaged("0", ["0", "1"], ["a.pak", "b.pak"]),
    ],
}


def test_every_error_has_a_message():
    kinds = set(every_error())
    assert len(kinds) > 15
    seen = {}
    for kind in kinds:
        assert kind in messages.ERRORS, kind
        for error in SPECIAL.get(kind) or [kind("internal words")]:
            for task in ("compress", "restore", "estimate", "delete"):
                text = messages.explain(error, "Fake Game", task)
                assert text[0].isupper() or text[0].isdigit()
                assert text.endswith("."), text
                assert "internal words" not in text and len(text) < 900
            seen.setdefault(text, set()).add(kind)
    assert all(len(kinds) == 1 for kinds in seen.values())


def test_trying_again_is_not_promised_for_more_than_one_damaged_part():
    one, more = messages.settle_damage(True), messages.settle_damage(False)
    assert "again" in one and "again" not in more
    for text in (one, more):
        assert "Nothing is lost" not in text and "Verify integrity" in text


def test_a_drive_error_tells_what_the_drive_said():
    error = DriveError("x")
    error.__cause__ = OSError(30, "Read-only file system")
    text = messages.explain(error, "Fake Game", "restore")
    assert "Read-only file system" in text


# Events


class Clock:
    def __init__(self):
        self.sent = []

    def __call__(self, name, data):
        self.sent.append((time.monotonic(), name, data))


def test_events_are_limited_and_the_last_one_arrives():
    clock = Clock()
    gap = 0.05
    events = events_module.Events(clock, logging.getLogger("test"), gap=gap)
    start = time.monotonic()
    events.start()
    number = 0

    def arrived():
        return [data for _, name, data in clock.sent if name == "job_progress"]

    def second_arrived():
        nonlocal number
        for _ in range(100):
            number += 1
            events.progress({"done": number})
        return len(arrived()) >= 2

    wait_until(second_arrived, "the second progress event")
    events.send("job_finished", {"ok": True})
    wait_until(lambda: clock.sent[-1][1] == "job_finished")
    # However slow this computer is, each one had to wait for the one before.
    assert len(arrived()) - 1 <= (time.monotonic() - start) / gap
    assert arrived()[-1] == {"done": number}
    events.stop()


def test_the_last_progress_arrives_when_nothing_follows():
    clock = Clock()
    events = events_module.Events(clock, logging.getLogger("test"), gap=0.02)
    events.start()
    events.progress({"done": 1})
    events.progress({"done": 2})
    events.progress({"state": "paused"})
    wait_until(lambda: clock.sent and clock.sent[-1][2] == {"state": "paused"})
    events.stop()


def test_an_event_that_cannot_be_sent_does_no_harm(deck):
    def refuse(name, data):
        raise RuntimeError("the loop is closed")

    deck.install()
    deck.start(emit=refuse)
    deck.service.compress(GAME, "fast")
    wait_until(lambda: deck.state() == "compressed")


def test_the_real_limit_is_four_per_second():
    import importlib.util

    spec = importlib.util.find_spec("shrinkray_service")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.EVENT_GAP >= 0.25
    assert 4 <= module.STEAM_LOOK <= 6


def test_the_time_left():
    pace = service_module.Pace()
    assert pace.seconds_left(0, 100, now=0) is None
    assert pace.seconds_left(10, 100, now=1) is None  # too early to tell
    assert pace.seconds_left(50, 100, now=5) == 5
    pace.restart()
    assert pace.seconds_left(50, 100, now=1000) is None
    assert pace.seconds_left(75, 100, now=1005) == 5


def test_the_lock_of_a_finished_job_is_free(packed):
    with open(packed.store().with_name(f"{GAME}.lock"), "rb+") as file:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert store_dir(find_games(packed.steam.root)[0]) == packed.store()

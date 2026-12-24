"""The game list and the job queue: what the interface can ask for.

This never imports decky. main.py gives it the folders, a logger and a function
that sends events, and runs the calls that read drives off Decky's event loop.

Three kinds of threads meet here:

- the callers' threads. An estimate runs on the one that asked for it
- one worker, which cleans up and then does the jobs, one at a time
- one thread that sends the events, so that no job has to wait for that

self.changed guards everything they share, and tells when it changed. It is never
held while a drive is read or written, or a slow drive would block Decky's loop.

What is on the drive always decides what state a game is in. The settings only
remember what can't be seen there: the names of the games on a card that is not
in the Deck, and which version of a game was compressed.
"""

import functools
import json
import logging
import os
import shutil
import threading
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterable, Optional

import shrinkray_messages as messages
from shrinkray_engine.control import Progress, ShouldStop
from shrinkray_engine.estimate import estimate, worth_it
from shrinkray_engine.methods import METHODS, find_tool
from shrinkray_engine.model import (
    AlreadyPacked,
    AppManifestUnreadable,
    BadStore,
    Busy,
    Conflict,
    Damaged,
    EngineError,
    Game,
    NoSpace,
    ToolFailed,
    UnsafePath,
)
from shrinkray_engine.pack import CHUNK_SIZE, pack, room_to_begin
from shrinkray_engine.recover import (
    State,
    clean_trash,
    discard_archive,
    inspect,
    resume,
    undo,
)
from shrinkray_engine.scan import (
    LibraryScan,
    candidate_files,
    check_files,
    find_libraries,
    read_game,
    scan_library,
)
from shrinkray_engine.space import expected_space, space_needed
from shrinkray_engine.store import Store, store_dir, stored_appids
from shrinkray_engine.unpack import unpack

EVENT_GAP = 0.25  # seconds between two job_progress events
STEAM_LOOK = 5.0  # seconds between two looks at a game's app manifest
LOOKS = 3  # how often to look before a game counts as uninstalled
LOOK_DELAY = 0.05  # seconds in between
PACE_WINDOW = 30.0  # seconds of work that the time left is judged by
PACE_LEAST = 3.0

READY = 4  # Steam's StateFlags for a game that is installed, with nothing to do
BUSY = (
    0x100  # an update is running
    | 0x400  # an update has started
    | 0x800  # uninstalling
    | 0x10000
    | 0x20000  # validating
    | 0x80000
    | 0x100000  # downloading
    | 0x200000  # staging
    | 0x400000  # committing
)

UNFINISHED = {State.PACKING: "compress", State.RESTORING: "restore"}


class Refused(Exception):
    """The answer is no, for a reason that the user can read."""

    def __init__(self, message: str, **more):
        super().__init__(message)
        self.message = message
        self.more = more  # what else the interface should know


class Ended(Exception):
    """An engine function was stopped before it was done. The job knows why."""


def answers(call: Callable) -> Callable:
    """Turn what a call returns or raises into what the interface gets."""

    @functools.wraps(call)
    def answer(self, *args, **options) -> dict:
        try:
            return sendable({"ok": True, **(call(self, *args, **options) or {})})
        except Refused as refusal:
            return sendable({"ok": False, "message": refusal.message, **refusal.more})
        except Exception:
            self.log.exception("%s failed", call.__name__)
            return {"ok": False, "message": messages.UNEXPECTED}

    return answer


def sendable(value):
    """The same with only real text in it.

    The name of a file or game need not be UTF-8, but Decky encodes every answer
    as such. It would never send one that can't be encoded.
    """
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, dict):
        return {key: sendable(each) for key, each in value.items()}
    if isinstance(value, (list, tuple)):
        return [sendable(each) for each in value]
    return value


# What the settings remember


class Settings:
    """The plugin's notes, in one file that is replaced in a single step.

    games holds, by app id, the name and library of each game that has compressed
    files, the depots it had when that began (None if unknown), and the problem
    its last job ended with, as {"kind", "message"} or None.
    """

    def __init__(self, path: Path, log: logging.Logger):
        self.path = Path(path)
        self.log = log
        self.lock = threading.Lock()
        self._games = {}
        self._modes = {}
        self._load()

    def _load(self) -> None:
        """Take what makes sense, and leave out the rest."""
        try:
            data = json.loads(self.path.read_bytes())
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError) as error:
            self.log.warning("the settings can't be read: %r", error)
            return
        for name, take in (("games", _known_game), ("update_modes", _known_mode)):
            part = data.get(name) if isinstance(data, dict) else None
            for key, value in part.items() if isinstance(part, dict) else ():
                value = take(value)
                if key.isascii() and key.isdigit() and value is not None:
                    (self._games if name == "games" else self._modes)[int(key)] = value

    def games(self) -> dict:
        with self.lock:
            return dict(self._games)

    def replace_game(
        self, appid: int, old: Optional[dict], new: Optional[dict]
    ) -> None:
        """Change what is known of a game, unless someone else did so meanwhile."""
        with self.lock:
            if self._games.get(appid) != old or old == new:
                return
            if new is None:
                del self._games[appid]
            else:
                self._games[appid] = new
            self._save_or_log()

    def set_game(self, appid: int, new: Optional[dict]) -> None:
        self.replace_game(appid, self.games().get(appid), new)

    def mode(self, appid: int) -> Optional[int]:
        with self.lock:
            return self._modes.get(appid)

    def save_mode(self, appid: int, mode: int) -> int:
        """Keep a mode, unless there is one already, and return what is kept."""
        with self.lock:
            if appid not in self._modes:
                self._modes[appid] = mode
                try:
                    self._save()
                except OSError:
                    del self._modes[appid]
                    raise
            return self._modes[appid]

    def clear_mode(self, appid: int) -> None:
        with self.lock:
            if self._modes.pop(appid, None) is not None:
                self._save_or_log()

    def _save_or_log(self) -> None:
        try:
            self._save()
        except OSError as error:
            self.log.error("the settings can't be saved: %r", error)

    def _save(self) -> None:
        data = {
            "version": 1,
            "games": {str(key): value for key, value in self._games.items()},
            "update_modes": {str(key): value for key, value in self._modes.items()},
        }
        folder = self.path.parent
        os.makedirs(folder, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".tmp")
        with open(temporary, "wb") as file:
            file.write(json.dumps(data, indent=1).encode("ascii"))
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, self.path)
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _known_game(value) -> Optional[dict]:
    if not isinstance(value, dict):
        return None
    name, library = value.get("name"), value.get("library")
    if (
        not isinstance(name, str)
        or not isinstance(library, str)
        or not os.path.isabs(library)
        or "\0" in library
    ):
        return None
    depots = value.get("depots")
    if not isinstance(depots, list) or not all(
        isinstance(each, list) and list(map(type, each)) == [int, int]
        for each in depots
    ):
        depots = None
    problem = value.get("problem")
    if (
        not isinstance(problem, dict)
        or problem.get("kind") not in ("conflict", "damaged", "stopped")
        or not isinstance(problem.get("message"), str)
    ):
        problem = None
    return {"name": name, "library": library, "depots": depots, "problem": problem}


def _known_mode(value) -> Optional[int]:
    return value if type(value) is int and value >= 0 else None


# Events


class Events:
    """Sends events in order, on a thread of its own.

    Of the progress events, only the latest is kept while the one before was sent
    less than gap seconds ago. It is sent as soon as that time is over, so the
    last one always arrives.
    """

    PROGRESS = "job_progress"

    def __init__(
        self, emit: Callable[[str, dict], None], log: logging.Logger, gap: float
    ):
        self.emit = emit
        self.log = log
        self.gap = gap
        self.waiting = deque()
        self.changed = threading.Condition()
        self.next_progress = 0.0
        self.stopping = False
        self.thread = threading.Thread(target=self._run, daemon=True, name="events")

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        with self.changed:
            self.stopping = True
            self.changed.notify_all()

    def progress(self, data: dict) -> None:
        with self.changed:
            if self.waiting and self.waiting[-1][0] == self.PROGRESS:
                self.waiting.pop()
            self._add(self.PROGRESS, data)

    def send(self, name: str, data: dict) -> None:
        with self.changed:
            self._add(name, data)

    def _add(self, name: str, data: dict) -> None:
        self.waiting.append((name, data))
        self.changed.notify_all()

    def _run(self) -> None:
        while (event := self._next()) is not None:
            name, data = event
            try:
                self.emit(name, sendable(data))
            except Exception as error:
                self.log.warning("the event %s was not sent: %r", name, error)

    def _next(self) -> Optional[tuple]:
        with self.changed:
            while not self.stopping:
                left = None
                if self.waiting:
                    if self.waiting[0][0] != self.PROGRESS:
                        return self.waiting.popleft()
                    left = self.next_progress - time.monotonic()
                    if left <= 0:
                        self.next_progress = time.monotonic() + self.gap
                        return self.waiting.popleft()
                self.changed.wait(left)
            return None


# Jobs


class Pace:
    """How long a step will still take, judged by the last seconds of work."""

    def __init__(self):
        self.seen = deque()  # (time, bytes done)

    def restart(self) -> None:
        """Forget it, because of a new step or a pause."""
        self.seen.clear()

    def seconds_left(self, done: int, total: int, now: float) -> Optional[int]:
        """None while it is too early to tell."""
        if not self.seen or now - self.seen[-1][0] >= 0.5:
            self.seen.append((now, done))
        while len(self.seen) > 2 and now - self.seen[1][0] > PACE_WINDOW:
            self.seen.popleft()
        since, before = self.seen[0]
        if now - since < PACE_LEAST or done <= before:
            return None
        return round((total - done) * (now - since) / (done - before))


@dataclass(eq=False)
class Job:
    """One request. What the interface can change is guarded by Service.changed."""

    appid: int
    name: str
    kind: str  # "compress", "decompress", "resume" or "undo"
    method: Optional[str] = None
    even_if_updated: bool = False

    step: str = "prepare"
    done: int = 0
    total: int = 0  # 0 while it is not known
    paused_by: Optional[str] = None
    pace: Pace = field(default_factory=Pace)

    cancelled: bool = False
    turning_back: bool = False
    closed: bool = False  # how it ends is settled, so it can't be cancelled
    halted: Optional[str] = None  # why Steam made it stop

    game: Optional[Game] = None  # once it is allowed to begin
    compresses: bool = False  # the direction it is working in now
    next_look: float = 0.0  # when to look at Steam's app manifest again

    def report(self) -> dict:
        """What the interface gets to know."""
        turns_back = self.cancelled or self.turning_back
        waits = turns_back and not self.turning_back  # for the engine to stop
        return {
            "appid": self.appid,
            "name": self.name,
            "kind": self.kind,
            "step": "turn_back" if turns_back else self.step,
            "done": 0 if waits else self.done,
            "total": 0 if waits else self.total,
            "seconds_left": None
            if waits or self.paused_by or not self.total
            else self.pace.seconds_left(self.done, self.total, time.monotonic()),
            "state": "paused" if self.paused_by else "working",
            "paused_by": self.paused_by,
        }


# What is on the drives


@dataclass(frozen=True)
class Found:
    """A game that is installed, or whose compressed files are there.

    state is None if ShrinkRay's notes about it are damaged.
    """

    game: Game
    state: Optional[State]
    remembered: Optional[dict] = None  # what the settings know of its archive
    shares_with: Optional[str] = None  # another game in the same install folder
    is_leftover: bool = False
    is_readable: bool = True  # Steam's app manifest

    @property
    def name(self) -> str:
        return self.game.name

    @property
    def has_archive(self) -> bool:
        return self.state is not State.NONE

    @property
    def updated(self) -> bool:
        """Whether Steam has another version than the one that was compressed."""
        depots = self.remembered and self.remembered["depots"]
        return (
            depots is not None
            and self.has_archive
            and self.is_readable
            and not self.is_leftover
            and _as_list(self.game.depots) != depots
        )

    @property
    def problem(self) -> Optional[dict]:
        return self.remembered["problem"] if self.remembered else None

    def has_problem(self, *kinds: str) -> bool:
        return self.problem is not None and self.problem["kind"] in kinds


@dataclass(frozen=True)
class Survey:
    games: dict  # app id -> Found
    leftovers: dict  # app id -> Found
    away: dict  # app id -> what the settings know of a game on a missing drive
    remembered: dict  # the settings, as they were before the drives were read


def _as_list(depots: Iterable) -> list:
    return [list(depot) for depot in depots]


def _notes(game: Game, depots: Optional[list], problem: Optional[dict] = None) -> dict:
    return {
        "name": game.name,
        "library": str(game.library),
        "depots": depots,
        "problem": problem,
    }


def _same_place(one, other) -> bool:
    return os.path.realpath(one) == os.path.realpath(other)


def state_of(game: Game) -> Optional[State]:
    """The state of a game's store, or None if it is damaged."""
    try:
        return inspect(store_dir(game))
    except BadStore:
        return None
    except EngineError:
        return State.UNAVAILABLE


def refused_by_steam(game: Game, compresses: bool) -> Optional[str]:
    """Why Steam's state of a game does not allow to work on it now."""
    if game.state_flags & BUSY:
        return messages.steam_is_busy(game.name)
    if compresses and game.state_flags != READY:
        return messages.steam_has_plans(game.name)
    return None


def compresses_next(call: str, state: Optional[State]) -> bool:
    """Whether a call will compress the game, not restore it."""
    if call in ("resume", "undo"):
        return (call == "resume") == (state is State.PACKING)
    return call == "compress"


class Service:
    """Everything the interface can ask for. See the table of calls in main.py."""

    def __init__(
        self,
        steam_root: Path,
        settings_file: Path,
        bin_dir: Optional[Path],
        log: logging.Logger,
        emit: Callable[[str, dict], None],
        chunk_size: int = CHUNK_SIZE,
    ):
        self.steam_root = Path(steam_root)
        self.bin_dir = bin_dir
        self.log = log
        self.chunk_size = chunk_size
        self.settings = Settings(settings_file, log)
        self.events = Events(emit, log, EVENT_GAP)

        self.changed = threading.Condition()
        self.queue = deque()
        self.current: Optional[Job] = None
        self.running = frozenset()  # app ids of the games that run now
        self.estimating: Optional[int] = None  # the app id
        self.wanted_estimate: Optional[object] = None  # of the latest request
        self.estimate_turn = threading.Lock()
        self.ratios = {}  # app id -> (depots, {method: ratio}) of its last estimate
        self.stopping = False
        # A daemon, or Decky's process could not end while it waits for a drive.
        self.worker = threading.Thread(target=self._work, daemon=True, name="jobs")

    # Starting and stopping

    def start(self) -> None:
        self.events.start()
        self.worker.start()

    def request_stop(self) -> None:
        """Have everything stop where it is. This returns at once."""
        with self.changed:
            self.stopping = True
            self.queue.clear()
            self.changed.notify_all()
        self.events.stop()

    @property
    def stopped(self) -> bool:
        return self.stopping and not self.worker.is_alive()

    def stop(self, timeout: float) -> bool:
        """request_stop, and wait. Returns whether the worker has ended."""
        self.request_stop()
        self.worker.join(timeout)
        return self.stopped

    # Calls: the list

    @answers
    def list_games(self) -> dict:
        survey = self._survey()
        self._remember_what_is_there(survey)
        with self.changed:
            job = self.current.report() if self.current else None
            queue = [
                {"appid": each.appid, "name": each.name, "kind": each.kind}
                for each in self.queue
            ]
            running = self.running
        free = {}
        entries = []
        for found in (*survey.games.values(), *survey.leftovers.values()):
            library = found.game.library
            if library not in free:
                free[library] = _free_space(library)
            entry = self._entry(found, found.game.appid in running, free[library])
            if found.is_leftover:
                entry["state"] = "leftover"
            elif job and job["appid"] == entry["appid"]:
                self._occupied(entry, job["state"])
            elif any(each["appid"] == entry["appid"] for each in queue):
                self._occupied(entry, "queued")
            entries.append(entry)
        away = [_away_entry(appid, notes) for appid, notes in survey.away.items()]
        games = [entry for entry in entries if entry["state"] != "leftover"] + away
        return {
            "games": sorted(games, key=lambda entry: entry["name"].casefold()),
            "leftovers": [entry for entry in entries if entry["state"] == "leftover"],
            "job": job,
            "queue": queue,
        }

    def _entry(self, found: Found, is_running: bool, free: Optional[int]) -> dict:
        refusals = {
            call: self._refusal(call, found, is_running)
            for call in ("compress", "decompress", "resume", "undo", "delete")
        }
        entry = {
            "appid": found.game.appid,
            "name": found.name,
            "size": found.game.size,
            "state": _state_name(found),
            "unfinished": UNFINISHED.get(found.state),
            "saved_bytes": 0,
            "method": None,
            "can_compress": refusals["compress"] is None,
            "can_restore": refusals["decompress"] is None,
            "can_resume": refusals["resume"] is None,
            "can_undo": refusals["undo"] is None,
            "can_delete": refusals["delete"] is None,
            "updated": found.updated,
            "problem": None,
            "reason": _reason(found, refusals),
            "restore_needs": None,
            "free": free,
        }
        if found.has_archive and found.has_problem("conflict", "damaged"):
            entry["problem"] = found.problem["kind"]
        if found.state in (State.PACKED, State.PACKING, State.RESTORING):
            store = Store(store_dir(found.game))
            # A job may be changing the store right now.
            with suppress(EngineError, OSError):
                entry["method"] = store.read_manifest()["method"]
                if found.state is State.PACKED:
                    entry["saved_bytes"] = _saved_bytes(store)
                if not found.is_leftover:
                    entry["restore_needs"] = space_needed(store)
        return entry

    @staticmethod
    def _occupied(entry: dict, state: str) -> None:
        entry["state"] = state
        entry["reason"] = None
        for call in ("compress", "restore", "resume", "undo", "delete"):
            entry[f"can_{call}"] = False

    # Calls: estimates

    @answers
    def get_estimates(self, appid) -> dict:
        """Sample a game. A newer request, or cancel_estimates, ends this one."""
        appid = _checked_appid(appid)
        request = object()
        with self.changed:
            self._refuse_if_busy_with(appid)
            self.wanted_estimate = request
        with self.estimate_turn:
            with self.changed:
                if self._is_unwanted(request):
                    raise Refused(messages.ESTIMATE_CANCELLED, cancelled=True)
                self._refuse_if_busy_with(appid)
                self.estimating = appid
            try:
                return self._estimate(appid, lambda: self._is_unwanted(request))
            finally:
                with self.changed:
                    self.estimating = None
                    self.changed.notify_all()

    def _is_unwanted(self, request: object) -> bool:
        return self.stopping or self.wanted_estimate is not request

    def _estimate(self, appid: int, should_stop: ShouldStop) -> dict:
        game = self._allowed("compress", appid).game
        try:
            candidates = candidate_files(game, self.steam_root)
            files = candidates.files
            estimates = estimate(
                game, files, self.bin_dir, lambda done, total: None, should_stop
            )
        except EngineError as error:
            self.log.warning("no estimate for %s: %r", appid, error)
            raise Refused(messages.explain(error, game.name, "estimate")) from error
        if estimates is None:
            raise Refused(messages.ESTIMATE_CANCELLED, cancelled=True)
        total = sum(file.size for file in files)
        ratios = {
            each.method: 1 - each.saved_bytes / total if total else 1.0
            for each in estimates
        }
        with self.changed:
            self.ratios[appid] = (game.depots, ratios)
        return {
            "estimates": [
                {
                    "method": each.method,
                    "label": METHODS[each.method].label,
                    "saved_bytes": each.saved_bytes,
                    "compress_seconds": each.compress_seconds,
                    "restore_seconds": each.restore_seconds,
                    "restore_needs": expected_space(game, files, ratios[each.method]),
                }
                for each in estimates
            ],
            "worth_it": worth_it(estimates, game.size),
            "total": total,
            "free": _free_space(game.library),
            "missing_lists": len(candidates.missing_lists),
        }

    @answers
    def cancel_estimates(self) -> None:
        with self.changed:
            self.wanted_estimate = None

    # Calls: jobs

    @answers
    def compress(self, appid, method=None) -> None:
        if not isinstance(method, str) or method not in METHODS:
            raise Refused(messages.BAD_METHOD)
        self._enqueue("compress", appid, method=method)

    @answers
    def decompress(self, appid, even_if_updated=False) -> None:
        self._enqueue("decompress", appid, even_if_updated=even_if_updated is True)

    @answers
    def resume(self, appid, even_if_updated=False) -> None:
        self._enqueue("resume", appid, even_if_updated=even_if_updated is True)

    @answers
    def undo(self, appid, even_if_updated=False) -> None:
        self._enqueue("undo", appid, even_if_updated=even_if_updated is True)

    def _enqueue(self, kind: str, appid, **options) -> None:
        appid = _checked_appid(appid)
        with self.changed:
            self._refuse_if_taken(appid)
        found = self._allowed(kind, appid, options.get("even_if_updated", False))
        job = Job(appid, found.name, kind, **options)
        with self.changed:
            if self.stopping:
                raise Refused(messages.STOPPING)
            self._refuse_if_taken(appid)
            self.queue.append(job)
            self.changed.notify_all()
        self.events.send("library_changed", {})

    @answers
    def cancel(self, appid) -> None:
        """This only touches memory, so it may be called on Decky's loop."""
        appid = _checked_appid(appid)
        with self.changed:
            queued = [job for job in self.queue if job.appid == appid]
            for job in queued:
                self.queue.remove(job)
            job = self.current
            if not queued:
                if job is None or job.appid != appid:
                    raise Refused(messages.NOT_WORKING)
                if job.closed:
                    raise Refused(messages.JUST_FINISHED)
                if job.kind == "undo":
                    raise Refused(messages.UNDO_RUNS)
                if job.cancelled:
                    raise Refused(messages.ALREADY_CANCELLED)
                job.cancelled = True
                self.changed.notify_all()
                self._show(job)
        if queued:
            self.events.send("library_changed", {})

    @answers
    def delete_archive(self, appid) -> dict:
        appid = _checked_appid(appid)
        with self.changed:
            self._refuse_if_taken(appid)
        survey = self._survey()
        found = survey.leftovers.get(appid) or self._find(survey, appid)
        refusal = self._refusal("delete", found, self._is_running(appid))
        if refusal:
            raise Refused(refusal)
        try:
            discard_archive(found.game)
        except EngineError as error:
            self.log.warning("the archive of %s was not deleted: %r", appid, error)
            raise Refused(messages.explain(error, found.name, "delete")) from error
        self.settings.replace_game(appid, survey.remembered.get(appid), None)
        self.events.send("library_changed", {})
        return {"message": messages.deleted(found.name, not found.is_leftover)}

    @answers
    def set_running_games(self, appids) -> None:
        """This only touches memory, so it may be called on Decky's loop.

        It has to be: on threads, two calls could overtake each other.
        """
        if not isinstance(appids, list) or not set(map(type, appids)) <= {int}:
            raise Refused(messages.BAD_RUNNING)
        with self.changed:
            self.running = frozenset(appids)
            self.changed.notify_all()

    # Calls: Steam's update setting

    @answers
    def get_update_mode(self, appid) -> dict:
        return {"mode": self.settings.mode(_checked_appid(appid))}

    @answers
    def save_update_mode(self, appid, mode) -> dict:
        """Keep the user's own setting. One that is kept already stays.

        Because later, Steam has the one that the plugin set.
        """
        appid = _checked_appid(appid)
        if _known_mode(mode) is None:
            raise Refused(messages.BAD_MODE)
        try:
            return {"mode": self.settings.save_mode(appid, mode)}
        except OSError as error:
            self.log.error("the update mode of %s was not saved: %r", appid, error)
            raise Refused(messages.MODE_NOT_SAVED) from error

    @answers
    def clear_update_mode(self, appid) -> None:
        self.settings.clear_mode(_checked_appid(appid))

    # What is allowed

    def _refuse_if_busy_with(self, appid: int) -> None:
        if self.current and self.current.appid == appid:
            raise Refused(messages.working_on(self.current.name))

    def _refuse_if_taken(self, appid: int) -> None:
        self._refuse_if_busy_with(appid)
        for job in self.queue:
            if job.appid == appid:
                raise Refused(messages.already_queued(job.name))

    def _is_running(self, appid: int) -> bool:
        with self.changed:
            return appid in self.running

    def _allowed(
        self, call: str, appid: int, even_if_updated: bool = False
    ) -> Found:
        """The game, if the call is allowed for it right now."""
        found = self._find(self._survey(), appid)
        refusal = self._refusal(call, found, self._is_running(appid))
        if refusal:
            raise Refused(refusal)
        restores = not compresses_next(call, found.state)
        if found.updated and restores and not even_if_updated:
            raise Refused(messages.updated(found.name), choice="updated")
        return found

    @staticmethod
    def _find(survey: Survey, appid: int) -> Found:
        """An installed game."""
        if appid in survey.games:
            return survey.games[appid]
        if appid in survey.leftovers:
            raise Refused(messages.leftover(survey.leftovers[appid].name))
        if appid in survey.away:
            raise Refused(messages.unavailable(survey.away[appid]["name"]))
        raise Refused(messages.not_installed("this game"))

    @staticmethod
    def _refusal(call: str, found: Found, is_running: bool) -> Optional[str]:
        """Why a call is not allowed for a game, or None if it is.

        The game list, the calls and the start of every job ask this.
        """
        name, state = found.name, found.state
        if state is State.UNAVAILABLE:
            return messages.unavailable(name)
        if not found.is_readable:
            return messages.explain(AppManifestUnreadable(), name, call)
        if is_running:
            return messages.running(name)
        if call == "delete":
            if not found.has_archive:
                return messages.no_archive(name)
            may_go = (
                found.is_leftover
                or state is None
                or found.updated
                or found.has_problem("conflict", "damaged")
            )
            return None if may_go else messages.keep_archive(name)
        if found.is_leftover:
            return messages.leftover(name)
        if state is None:
            return messages.damaged_notes(name)
        if call == "compress":
            if state is State.PACKED:
                return messages.already_compressed(name)
            if state is not State.NONE:
                return messages.interrupted(name, state)
        elif call == "decompress":
            if state is State.NONE:
                return messages.not_compressed(name)
            if state is not State.PACKED:
                return messages.interrupted(name, state)
        elif state not in UNFINISHED:
            return messages.nothing_unfinished(name)
        compresses = compresses_next(call, state)
        refusal = refused_by_steam(found.game, compresses)
        if refusal is None and compresses:
            if found.updated:
                return messages.updated_unfinished(name)
            if found.shares_with is not None:
                return messages.shared_folder(name, found.shares_with)
        return refusal

    # Reading the drives

    def _survey(self) -> Survey:
        """Every game that Steam has, and everything that is compressed."""
        remembered = self.settings.games()
        games, leftovers = {}, {}
        for library in self._libraries(remembered):
            try:
                scan, stored = self._look_at(library)
            except EngineError as error:
                self.log.warning("the library %r can't be read: %r", library, error)
                continue
            for game in scan.games:
                state = state_of(game) if game.appid in stored else State.NONE
                notes = _notes_about(game, state, remembered)
                before = games.get(game.appid)
                if before is None or not before.has_archive:
                    games[game.appid] = Found(game, state, notes)
            known = {game.appid for game in scan.games}
            for appid in set(stored) - known:
                game = _stored_game(library, appid, remembered)
                state = state_of(game)
                notes = _notes_about(game, state, remembered)
                if state is State.NONE:
                    continue
                if appid not in scan.listed:
                    leftovers[appid] = Found(game, state, notes, is_leftover=True)
                elif appid in scan.unreadable:
                    games[appid] = Found(game, state, notes, is_readable=False)
        away = {
            appid: notes
            for appid, notes in remembered.items()
            if appid not in games and appid not in leftovers
        }
        return Survey(_with_shared_folders(games), leftovers, away, remembered)

    def _libraries(self, remembered: dict) -> list:
        """Steam's libraries, and those of the settings.

        Steam's own list can be half written at this moment.
        """
        try:
            libraries = find_libraries(self.steam_root)
        except EngineError as error:
            self.log.warning("the list of libraries can't be read: %r", error)
            libraries = []
        places = {os.path.realpath(library): library for library in libraries}
        for notes in remembered.values():
            library = Path(notes["library"])
            if os.path.isdir(library / "steamapps"):
                places.setdefault(os.path.realpath(library), library)
        return list(places.values())

    @staticmethod
    def _look_at(library: Path) -> tuple:
        """(what Steam has in a library, the app ids that have a store there).

        Steam can be writing an app manifest, or replacing it by a new one. So
        what is odd is looked at more than once, and a game only counts as
        uninstalled if no look found its app manifest.
        """
        games = {}
        listed = unreadable = frozenset()
        for look in range(LOOKS):
            if look:
                time.sleep(LOOK_DELAY)
            # The stores come first: one that is made in between belongs to a
            # game that is listed.
            stored = stored_appids(library)
            scan = scan_library(library)
            listed |= scan.listed
            unreadable |= scan.unreadable
            games.update((game.appid, game) for game in scan.games)
            if not scan.unreadable and scan.listed.issuperset(stored):
                break
        return LibraryScan(
            list(games.values()), listed, unreadable - games.keys()
        ), stored

    def _remember_what_is_there(self, survey: Survey) -> None:
        """Bring the settings in line with the drives."""
        with self.changed:
            busy_with = self.current.appid if self.current else None
        for appid, found in {**survey.games, **survey.leftovers}.items():
            old = survey.remembered.get(appid)
            if appid == busy_with or found.state is State.UNAVAILABLE:
                continue
            if found.has_archive:
                notes = found.remembered or _notes(found.game, None)
                new = {**notes, "library": str(found.game.library)}
                self.settings.replace_game(appid, old, new)
            elif old and _same_place(old["library"], found.game.library):
                self.settings.replace_game(appid, old, None)

    # The worker

    def _work(self) -> None:
        self._clean_trash()
        while (job := self._next_job()) is not None:
            self.events.send("library_changed", {})
            self._show(job)
            try:
                end = self._do(job)
            except Exception:
                self.log.exception("the job %s for %s failed", job.kind, job.appid)
                end = (False, messages.UNEXPECTED, None)
            try:
                if end is not None:
                    self._remember_end(job, *end)
            except Exception:
                self.log.exception("the end of the job was not remembered")
            with self.changed:
                self.current = None
                if self.stopping:
                    return
            if end is not None:
                ok, message, _ = end
                self.events.send(
                    "job_finished",
                    {
                        "appid": job.appid,
                        "name": job.name,
                        "kind": job.kind,
                        "ok": ok,
                        "message": message,
                    },
                )
            self.events.send("library_changed", {})

    def _clean_trash(self) -> None:
        try:
            for library in self._libraries(self.settings.games()):
                if self.stopping:
                    return
                try:
                    clean_trash(library)
                except EngineError as error:
                    self.log.warning("%r was not cleaned: %r", library, error)
        except Exception:
            self.log.exception("the cleaning failed")

    def _next_job(self) -> Optional[Job]:
        with self.changed:
            while not self.stopping:
                if self.queue:
                    self.current = self.queue.popleft()
                    return self.current
                self.changed.wait()
            return None

    def _do(self, job: Job) -> Optional[tuple]:
        """Do a job, or turn it back if it is cancelled.

        Returns (ok, message, the error if there was one), or None if the plugin
        is being stopped.
        """
        message = error = None
        try:
            message = self._perform(job)
        except Ended:
            pass
        except Refused as refusal:
            message, error = refusal.message, refusal
        except EngineError as caught:
            self.log.warning("%s of %s stopped: %r", job.kind, job.appid, caught)
            error = caught
        if error or message is None:
            if self.stopping:
                return None
            if job.halted:
                return False, self._with_outcome(job, job.halted), None
        # Somebody else has made this archive, or is working with it now.
        is_foreign = isinstance(error, (AlreadyPacked, Busy))
        if self._is_cancelled(job) and not is_foreign:
            return self._turn_back(job)
        if error is None:
            return True, message, None
        if message is None:
            message = self._explain(job, error)
        return False, message, error

    def _is_cancelled(self, job: Job) -> bool:
        """Whether a job was cancelled. If not, it can't be any more."""
        with self.changed:
            job.closed = not job.cancelled
            return job.cancelled

    def _perform(self, job: Job) -> str:
        """Returns what to tell the user when all went well."""
        found = self._begin(job)
        game = found.game
        if job.kind == "compress":
            return self._compress(job, game)
        kept = []
        call = {"decompress": unpack, "resume": resume, "undo": undo}[job.kind]
        step = "compress" if job.compresses else "restore"
        if job.compresses:
            self._run(job, step, functools.partial(call, game, self.bin_dir))
            return messages.compressed(job.name, _saved_bytes(Store(store_dir(game))))
        self._run(
            job,
            step,
            lambda progress, should_stop: call(
                game, self.bin_dir, progress, should_stop, kept.append
            ),
        )
        is_known = found.remembered and found.remembered["depots"] is not None
        return messages.restored(job.name, kept, found.updated or not is_known)

    def _begin(self, job: Job) -> Found:
        """Look again whether a job is allowed. It may have waited for hours."""
        self._hold(job)
        found = self._allowed(job.kind, job.appid, job.even_if_updated)
        with self.changed:
            job.game = found.game
            job.compresses = compresses_next(job.kind, found.state)
            job.next_look = time.monotonic() + STEAM_LOOK
        if found.problem:
            self.settings.set_game(job.appid, {**found.remembered, "problem": None})
        return found

    def _compress(self, job: Job, game: Game) -> str:
        method = METHODS[job.method]
        candidates = candidate_files(game, self.steam_root)
        if not candidates.files:
            raise Refused(
                messages.nothing_to_compress(job.name, len(candidates.missing_lists))
            )
        # The check can take long. So what can be known before is found out now.
        find_tool(method.tool, self.bin_dir)
        ratio = self._expected_ratio(game, job.method)
        needed = room_to_begin(candidates.files, ratio, self.chunk_size)
        free = shutil.disk_usage(game.library).free
        if free < needed:
            raise NoSpace(needed, free)

        files = self._run(
            job, "check", functools.partial(check_files, game, candidates.files)
        )
        if not files:
            raise Refused(messages.nothing_to_compress(job.name, 0))
        found = self._allowed("compress", job.appid)
        if found.game.depots != game.depots or found.game.library != game.library:
            raise Refused(messages.changed_during_check(job.name))
        self.settings.set_game(job.appid, _notes(game, _as_list(game.depots)))
        result = self._run(
            job,
            "compress",
            lambda progress, should_stop: pack(
                game,
                files,
                method,
                self.bin_dir,
                progress,
                should_stop,
                chunk_size=self.chunk_size,
                expected_ratio=ratio,
            ),
        )
        return messages.compressed(
            job.name, result.original_bytes - result.compressed_bytes
        )

    def _expected_ratio(self, game: Game, method: str) -> float:
        """How small the largest file may get, with room to spare.

        The estimate is about the whole game, and one file can be worse.
        """
        with self.changed:
            depots, ratios = self.ratios.get(game.appid, (None, {}))
        if depots != game.depots:
            return 1.0
        return min(1.0, ratios.get(method, 1.0) * 1.2 + 0.05)

    def _turn_back(self, job: Job) -> tuple:
        """Undo what a cancelled job did. What is on the drive tells what that is.

        The engine's undo turns back whatever state a game is in. For a restore
        that has not begun, that would be the compression.
        """
        name = job.name
        if job.game is None:
            return True, messages.cancelled(name, State.NONE), None
        was_compressing = job.compresses
        state = state_of(job.game)
        if was_compressing:
            if state is State.NONE:
                return True, messages.cancelled(name, state), None
        elif state is State.PACKED:
            return True, messages.cancelled(name, state), None
        elif state is State.NONE:
            return True, messages.too_late(name), None
        with self.changed:
            job.turning_back = True
            job.compresses = not was_compressing
            job.next_look = 0.0
        try:
            self._run(
                job, "turn_back", functools.partial(undo, job.game, self.bin_dir)
            )
        except Ended:
            if job.halted:
                return False, self._with_outcome(job, job.halted), None
            return None
        except EngineError as error:
            self.log.warning("turning back %s stopped: %r", job.appid, error)
            return False, self._explain(job, error), error
        return True, messages.cancelled(name, state_of(job.game)), None

    def _run(self, job: Job, step: str, work: Callable[[Progress, ShouldStop], object]):
        """Let the engine work, and follow it. Raises Ended if it was stopped."""
        with self.changed:
            job.step = step
            job.done = job.total = 0
            job.pace.restart()
        self._show(job)

        def progress(done: int, total: int) -> None:
            with self.changed:
                job.done, job.total = done, total
            self._show(job)
            self._hold(job)

        self._hold(job)
        result = work(progress, lambda: self._must_end(job))
        # None, False and an uncompleted PackResult are how the engine says it.
        if result is None or not getattr(result, "completed", result is not False):
            raise Ended
        return result

    def _show(self, job: Job) -> None:
        with self.changed:
            self.events.progress(job.report())

    def _must_end(self, job: Job) -> bool:
        return (
            self.stopping
            or job.halted is not None
            or (job.cancelled and not job.turning_back)
        )

    def _hold(self, job: Job) -> None:
        """Wait here while the job is paused, and keep an eye on Steam.

        This also comes before a job takes the lock of its game, which an estimate
        may hold. While it is the current job, no estimate of its game can begin.

        Raises Ended before the engine has begun, if the job must end. While the
        engine works, it asks for that itself.
        """
        while True:
            self._look_at_steam(job)
            with self.changed:
                reason = self._pause_reason()
                if reason is None or self._must_end(job):
                    reason = None
                has_changed = reason != job.paused_by
                if has_changed:
                    job.paused_by = reason
                    job.pace.restart()
            if has_changed:
                self._show(job)
            if reason is None:
                break
            with self.changed:
                if self._pause_reason() == reason and not self._must_end(job):
                    self.changed.wait(STEAM_LOOK or 0.01)
        if job.total == 0 and self._must_end(job):
            raise Ended

    def _pause_reason(self) -> Optional[str]:
        if self.running:
            return "game"
        return "estimate" if self.estimating is not None else None

    def _look_at_steam(self, job: Job) -> None:
        """Halt the job if Steam has begun to change the game."""
        game = job.game
        if game is None or job.halted or time.monotonic() < job.next_look:
            return
        job.next_look = time.monotonic() + STEAM_LOOK
        try:
            now = self._read_game_patiently(game)
        except EngineError:
            return  # it is being written; a missing drive is found by the engine
        if now is None:
            job.halted = messages.uninstalled_meanwhile(job.name)
        elif refused_by_steam(now, job.compresses) or now.depots != game.depots:
            job.halted = messages.steam_began(job.name)

    @staticmethod
    def _read_game_patiently(game: Game) -> Optional[Game]:
        for look in range(LOOKS):
            if look:
                time.sleep(LOOK_DELAY)
            now = read_game(game.library, game.appid)
            if now is not None:
                return now
        return None

    # How a job ended

    def _explain(self, job: Job, error: EngineError) -> str:
        task = "compress" if job.compresses else "restore"
        text = messages.explain(error, job.name, task)
        return text if messages.tells_all(error) else self._with_outcome(job, text)

    @staticmethod
    def _with_outcome(job: Job, text: str) -> str:
        state = state_of(job.game) if job.game else None
        return f"{text} {messages.outcome(job.name, state)}".rstrip()

    def _remember_end(
        self, job: Job, ok: bool, message: str, error: Optional[Exception]
    ) -> None:
        """Keep what the user has to know the next time they look at the game."""
        if job.game is None:
            return
        state = state_of(job.game)
        old = self.settings.games().get(job.appid)
        if state is State.NONE:
            self.settings.replace_game(job.appid, old, None)
        elif state is not State.UNAVAILABLE and not ok:
            problem = {"kind": _problem_kind(error), "message": message}
            if message == messages.UNEXPECTED:
                problem = None  # what the list says without one is of more use
            notes = old or _notes(job.game, None)
            self.settings.replace_game(job.appid, old, {**notes, "problem": problem})


def _problem_kind(error: Optional[Exception]) -> str:
    if isinstance(error, Conflict):
        return "conflict"
    if isinstance(error, (Damaged, BadStore)):
        cause = error.__cause__
        if not (isinstance(cause, ToolFailed) and cause.killed):
            return "damaged"
    return "stopped"


def _checked_appid(appid) -> int:
    if type(appid) is not int or appid < 1:
        raise Refused(messages.BAD_GAME)
    return appid


def _free_space(library: Path) -> Optional[int]:
    try:
        return shutil.disk_usage(library).free
    except OSError:
        return None


def _saved_bytes(store: Store) -> int:
    original = sum(file["size"] for file in store.read_manifest()["files"])
    verified = store.verified().values()
    return original - sum(event["compressed_size"] for event in verified)


def _state_name(found: Found) -> str:
    if found.state is None:
        return "damaged"
    if found.state in UNFINISHED:
        return "damaged" if found.has_problem("damaged") else "interrupted"
    return {
        State.NONE: "normal",
        State.PACKED: "compressed",
        State.UNAVAILABLE: "unavailable",
    }[found.state]


def _reason(found: Found, refusals: dict) -> Optional[str]:
    """The one thing to tell about a game in the list."""
    if found.is_leftover:
        return messages.leftover(found.name)
    if found.state is State.NONE:
        return refusals["compress"]
    if found.updated:
        return messages.updated(found.name)
    if found.state in UNFINISHED and found.is_readable:
        if found.problem:
            return found.problem["message"]
        return messages.interrupted(found.name, found.state)
    if found.has_problem("conflict", "damaged"):
        return found.problem["message"]
    return refusals["decompress"]


def _away_entry(appid: int, notes: dict) -> dict:
    return {
        "appid": appid,
        "name": notes["name"],
        "size": 0,
        "state": "unavailable",
        "unfinished": None,
        "saved_bytes": 0,
        "method": None,
        "can_compress": False,
        "can_restore": False,
        "can_resume": False,
        "can_undo": False,
        "can_delete": False,
        "updated": False,
        "problem": None,
        "reason": messages.unavailable(notes["name"]),
        "restore_needs": None,
        "free": None,
    }


def _notes_about(
    game: Game, state: Optional[State], remembered: dict
) -> Optional[dict]:
    """What the settings know of this very archive.

    A card can be mounted in another place than before. But if the old place has
    an archive too, the notes are about that one.
    """
    notes = remembered.get(game.appid)
    if notes is None or state is State.NONE:
        return None
    if _same_place(notes["library"], game.library):
        return notes
    elsewhere = Path(notes["library"], "steamapps", ".shrinkray", str(game.appid))
    return None if elsewhere.is_dir() else notes


def _stored_game(library: Path, appid: int, remembered: dict) -> Game:
    """A game that Steam can't tell about, from what ShrinkRay knows of it."""
    common = library / "steamapps" / "common"
    name = remembered.get(appid, {}).get("name", f"game {appid}")
    # Without a name, this is no folder that the engine would touch.
    folder = common
    with suppress(BadStore, UnsafePath, OSError):
        manifest = Store(
            library / "steamapps" / ".shrinkray" / str(appid)
        ).read_manifest()
        name, folder = manifest["name"], common / manifest["install_dir"]
    return Game(appid, name, library, folder, 0, 0)


def _with_shared_folders(games: dict) -> dict:
    """Note for each game which other one is installed in the same folder."""
    folders = {}
    for found in games.values():
        # Steam and some drives take two spellings for the same folder.
        folder = os.path.realpath(found.game.install_dir).casefold()
        folders.setdefault(folder, []).append(found)
    for sharing in folders.values():
        for number, found in enumerate(sharing if len(sharing) > 1 else ()):
            other = sharing[number - 1].name
            games[found.game.appid] = replace(found, shares_with=other)
    return games

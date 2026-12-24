"""The game list and the job queue: what the interface can ask for.

This never imports decky. main.py gives it the folders, a logger and a function
that sends events, and runs the calls that read drives off Decky's event loop.

Three kinds of threads meet here:

- the callers' threads. An estimate runs on the one that asked for it
- one worker, which cleans up and then does the jobs, one at a time
- one thread that sends the events, so that no job has to wait for that

self.changed guards everything they share, and tells when it changed. It is never
held while a drive is read or written, or a slow drive would block Decky's loop.
"""

import functools
import logging
import shutil
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import shrinkray_messages as messages
from shrinkray_engine.control import Progress, ShouldStop
from shrinkray_engine.estimate import estimate, worth_it
from shrinkray_engine.methods import METHODS, find_tool
from shrinkray_engine.model import (
    AlreadyPacked,
    BadStore,
    Busy,
    Conflict,
    Damaged,
    EngineError,
    Game,
    NoSpace,
    ToolFailed,
)
from shrinkray_engine.pack import CHUNK_SIZE, pack, room_to_begin
from shrinkray_engine.recover import (
    State,
    clean_trash,
    discard_archive,
    resume,
    undo,
)
from shrinkray_engine.scan import candidate_files, check_files
from shrinkray_engine.space import expected_space
from shrinkray_engine.store import Store, store_dir
from shrinkray_engine.unpack import unpack
from shrinkray_events import EVENT_GAP, Events, sendable
from shrinkray_library import (
    Found,
    Survey,
    as_list,
    away_entry,
    compresses_next,
    free_space,
    libraries_of,
    list_entry,
    mark_occupied,
    notes_of,
    read_game_patiently,
    refusal_of,
    refused_by_steam,
    same_place,
    saved_bytes,
    state_of,
    survey,
)
from shrinkray_settings import Settings, known_mode

STEAM_LOOK = 5.0  # seconds between two looks at a game's app manifest
PACE_WINDOW = 30.0  # seconds of work that the time left is judged by
PACE_LEAST = 3.0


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
                free[library] = free_space(library)
            entry = list_entry(found, found.game.appid in running, free[library])
            if found.is_leftover:
                entry["state"] = "leftover"
            elif job and job["appid"] == entry["appid"]:
                mark_occupied(entry, job["state"])
            elif any(each["appid"] == entry["appid"] for each in queue):
                mark_occupied(entry, "queued")
            entries.append(entry)
        away = [away_entry(appid, notes) for appid, notes in survey.away.items()]
        games = [entry for entry in entries if entry["state"] != "leftover"] + away
        return {
            "games": sorted(games, key=lambda entry: entry["name"].casefold()),
            "leftovers": [entry for entry in entries if entry["state"] == "leftover"],
            "job": job,
            "queue": queue,
        }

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
            "free": free_space(game.library),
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
        refusal = refusal_of("delete", found, self._is_running(appid))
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
        if known_mode(mode) is None:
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
        refusal = refusal_of(call, found, self._is_running(appid))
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

    # The drives

    def _survey(self) -> Survey:
        return survey(self.steam_root, self.settings.games(), self.log)

    def _remember_what_is_there(self, survey: Survey) -> None:
        """Bring the settings in line with the drives."""
        with self.changed:
            busy_with = self.current.appid if self.current else None
        for appid, found in {**survey.games, **survey.leftovers}.items():
            old = survey.remembered.get(appid)
            if appid == busy_with or found.state is State.UNAVAILABLE:
                continue
            if found.has_archive:
                notes = found.remembered or notes_of(found.game, None)
                new = {**notes, "library": str(found.game.library)}
                self.settings.replace_game(appid, old, new)
            elif old and same_place(old["library"], found.game.library):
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
            for library in libraries_of(
                self.steam_root, self.settings.games(), self.log
            ):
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
            return messages.compressed(job.name, saved_bytes(Store(store_dir(game))))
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
        self.settings.set_game(job.appid, notes_of(game, as_list(game.depots)))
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
            now = read_game_patiently(game)
        except EngineError:
            return  # it is being written; a missing drive is found by the engine
        if now is None:
            job.halted = messages.uninstalled_meanwhile(job.name)
        elif refused_by_steam(now, job.compresses) or now.depots != game.depots:
            job.halted = messages.steam_began(job.name)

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
            notes = old or notes_of(job.game, None)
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

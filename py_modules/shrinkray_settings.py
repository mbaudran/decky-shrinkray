"""What the plugin remembers between two starts."""

import json
import logging
import os
import threading
from contextlib import suppress
from pathlib import Path
from typing import Optional

from shrinkray_engine.manifest import is_archive_id
from shrinkray_engine.model import Game


VERSION = 1
MAX_SECONDS = 10**9  # no restore takes longer, so more is a mistake


def notes_of(
    archive_id: str,
    game: Game,
    depots: Optional[list],
    problem: Optional[dict] = None,
    restore_seconds: Optional[float] = None,
) -> dict:
    """What to remember of an archive. library is where it was seen last.

    depots are those the game had when the compression began, or None if unknown.
    problem is how its last job ended, as problem_of gives it, or None.
    restore_seconds is how long a whole restore should take, or None if unknown.
    """
    return {
        "id": archive_id,
        "appid": game.appid,
        "name": game.name,
        "library": os.path.realpath(game.library),
        "depots": depots,
        "problem": problem,
        "restore_seconds": restore_seconds,
    }


def problem_of(
    kind: str, message: str, files: Optional[dict] = None, again: bool = False
) -> dict:
    """kind is one of these:

    - "conflict": files is what was in the way, as file_marks gives it
    - "damaged": a restore gave back all it could. again tells whether trying
      again makes sense
    - "unreadable": something can't be read, but more can be restored
    - "stopped": anything else
    """
    return {"kind": kind, "message": message, "files": files or {}, "again": again}


class Settings:
    """The plugin's notes, in one file that is replaced in a single step.

    There can be more than one archive of a game, and a card can be mounted
    anywhere. So notes are about the archive with one id.
    """

    def __init__(self, path: Path, log: logging.Logger):
        self.path = Path(path)
        self.log = log
        self.lock = threading.Lock()
        self._games = {}  # archive id -> notes
        self._modes = {}
        self._keeps_old_file = False  # it has something that a save would lose
        self._load()

    def _load(self) -> None:
        """Take what makes sense, and leave out the rest."""
        try:
            data = json.loads(self.path.read_bytes())
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError) as error:
            self.log.warning("the settings can't be read: %r", error)
            self._keeps_old_file = True
            return
        if not isinstance(data, dict):
            data = {}
        games, modes = data.get("games"), data.get("update_modes")
        for value in games if isinstance(games, list) else ():
            notes = known_notes(value)
            if notes is not None:
                self._games[notes["id"]] = notes
        for key, value in modes.items() if isinstance(modes, dict) else ():
            if key.isascii() and key.isdigit() and known_mode(value) is not None:
                self._modes[int(key)] = value
        if data != self._data():
            self.log.warning("the settings are damaged, or from another version")
            self._keeps_old_file = True

    def games(self) -> list:
        """The notes of every archive."""
        with self.lock:
            return list(self._games.values())

    def of(self, archive_id: str) -> Optional[dict]:
        with self.lock:
            return self._games.get(archive_id)

    def replace(self, old: Optional[dict], new: Optional[dict]) -> None:
        """Change the notes of one archive, unless someone else did so meanwhile.

        old or new can be None. Both are about the same archive. If they can't be
        saved, they still count until the plugin ends.
        """
        with self.lock:
            if self._change(old, new):
                self._save_or_log()

    def replace_safely(self, old: Optional[dict], new: Optional[dict]) -> None:
        """The same, but nothing has changed if this raises OSError."""
        with self.lock:
            before = dict(self._games)
            if self._change(old, new):
                try:
                    self._save()
                except OSError:
                    self._games = before
                    raise

    def _change(self, old: Optional[dict], new: Optional[dict]) -> bool:
        archive_id = (old or new or {}).get("id")
        if old == new or self._games.get(archive_id) != old:
            return False
        if new is None:
            del self._games[archive_id]
        else:
            self._games[archive_id] = new
        return True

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

    def _data(self) -> dict:
        return {
            "version": VERSION,
            "games": list(self._games.values()),
            "update_modes": {str(key): value for key, value in self._modes.items()},
        }

    def _save(self) -> None:
        folder = self.path.parent
        os.makedirs(folder, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".tmp")
        with open(temporary, "wb") as file:
            file.write(json.dumps(self._data(), indent=1).encode("ascii"))
            file.flush()
            os.fsync(file.fileno())
        if self._keeps_old_file:
            self._keep_old_file()
        os.replace(temporary, self.path)
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _keep_old_file(self) -> None:
        aside = self.path.with_name(self.path.name + ".old")
        number = 1
        while os.path.lexists(aside):
            number += 1
            aside = self.path.with_name(f"{self.path.name}.old-{number}")
        with suppress(FileNotFoundError):
            os.rename(self.path, aside)
        self._keeps_old_file = False


def known_notes(value) -> Optional[dict]:
    if not isinstance(value, dict):
        return None
    appid, name, library = map(value.get, ("appid", "name", "library"))
    if (
        not is_archive_id(value.get("id"))
        or type(appid) is not int
        or not isinstance(name, str)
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
    return {
        "id": value["id"],
        "appid": appid,
        "name": name,
        "library": library,
        "depots": depots,
        "problem": _known_problem(value.get("problem")),
        "restore_seconds": _known_seconds(value.get("restore_seconds")),
    }


def _known_seconds(value) -> Optional[float]:
    is_number = type(value) in (int, float)
    return value if is_number and 0 <= value <= MAX_SECONDS else None


def _known_problem(value) -> Optional[dict]:
    if (
        not isinstance(value, dict)
        or value.get("kind") not in ("conflict", "damaged", "unreadable", "stopped")
        or not isinstance(value.get("message"), str)
    ):
        return None
    files = value.get("files")
    if not isinstance(files, dict):
        files = {}
    again = value.get("again") is True
    return problem_of(value["kind"], value["message"], files, again)


def known_mode(value) -> Optional[int]:
    return value if type(value) is int and value >= 0 else None

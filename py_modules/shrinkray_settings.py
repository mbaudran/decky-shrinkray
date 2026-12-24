"""What the plugin remembers between two starts."""

import json
import logging
import os
import threading
from pathlib import Path
from typing import Optional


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
        for name, take in (("games", known_game), ("update_modes", known_mode)):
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


def known_game(value) -> Optional[dict]:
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


def known_mode(value) -> Optional[int]:
    return value if type(value) is int and value >= 0 else None

"""The games on the drives: which state each is in, and what is allowed for it.

What is on the drive always decides what state a game is in. The settings only
remember what can't be seen there: the names of the games on a card that is not
in the Deck, and which version of a game was compressed.
"""

import logging
import os
import shutil
import time
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterable, Optional

import shrinkray_messages as messages
from shrinkray_engine.model import (
    AppManifestUnreadable,
    BadStore,
    EngineError,
    Game,
    UnsafePath,
)
from shrinkray_engine.recover import State, inspect
from shrinkray_engine.scan import (
    LibraryScan,
    find_libraries,
    read_game,
    scan_library,
)
from shrinkray_engine.space import space_needed
from shrinkray_engine.store import Store, store_dir, stored_appids

LOOKS = 3  # how often to look before a game counts as uninstalled
LOOK_DELAY = 0.05  # seconds in between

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
            and as_list(self.game.depots) != depots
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


def as_list(depots: Iterable) -> list:
    return [list(depot) for depot in depots]


def notes_of(
    game: Game, depots: Optional[list], problem: Optional[dict] = None
) -> dict:
    return {
        "name": game.name,
        "library": str(game.library),
        "depots": depots,
        "problem": problem,
    }


def same_place(one, other) -> bool:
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


def refusal_of(call: str, found: Found, is_running: bool) -> Optional[str]:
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


def survey(steam_root: Path, remembered: dict, log: logging.Logger) -> Survey:
    """Every game that Steam has, and everything that is compressed."""
    games, leftovers = {}, {}
    for library in libraries_of(steam_root, remembered, log):
        try:
            scan, stored = _look_at(library)
        except EngineError as error:
            log.warning("the library %r can't be read: %r", library, error)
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


def libraries_of(steam_root: Path, remembered: dict, log: logging.Logger) -> list:
    """Steam's libraries, and those of the settings.

    Steam's own list can be half written at this moment.
    """
    try:
        libraries = find_libraries(steam_root)
    except EngineError as error:
        log.warning("the list of libraries can't be read: %r", error)
        libraries = []
    places = {os.path.realpath(library): library for library in libraries}
    for notes in remembered.values():
        library = Path(notes["library"])
        if os.path.isdir(library / "steamapps"):
            places.setdefault(os.path.realpath(library), library)
    return list(places.values())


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


def read_game_patiently(game: Game) -> Optional[Game]:
    for look in range(LOOKS):
        if look:
            time.sleep(LOOK_DELAY)
        now = read_game(game.library, game.appid)
        if now is not None:
            return now
    return None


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
    if same_place(notes["library"], game.library):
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


# The list


def list_entry(found: Found, is_running: bool, free: Optional[int]) -> dict:
    refusals = {
        call: refusal_of(call, found, is_running)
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
                entry["saved_bytes"] = saved_bytes(store)
            if not found.is_leftover:
                entry["restore_needs"] = space_needed(store)
    return entry


def mark_occupied(entry: dict, state: str) -> None:
    entry["state"] = state
    entry["reason"] = None
    for call in ("compress", "restore", "resume", "undo", "delete"):
        entry[f"can_{call}"] = False


def saved_bytes(store: Store) -> int:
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


def away_entry(appid: int, notes: dict) -> dict:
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


def free_space(library: Path) -> Optional[int]:
    try:
        return shutil.disk_usage(library).free
    except OSError:
        return None

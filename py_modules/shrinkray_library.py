"""The games on the drives: which state each is in, and what is allowed for it.

What is on the drive always decides what state a game is in. The settings only
remember what can't be seen there: the names of the games on a card that is not
in the Deck, and which version of a game was compressed.
"""

import logging
import os
import shutil
import time
from collections import Counter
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
    LibraryMissing,
    NewerStore,
    OtherFolder,
    UnsafePath,
)
from shrinkray_engine.paths import resolve_inside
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

# The call that gives the files back
WAY_BACK = {
    State.PACKED: "decompress",
    State.RESTORING: "resume",
    State.PACKING: "undo",
}

MARKED_FILES = 100  # how many files in the way are remembered


@dataclass(frozen=True)
class Found:
    """A game that is installed, or whose compressed files are there.

    state is None if ShrinkRay can't work with its archive. trouble tells why.
    """

    game: Game
    state: Optional[State]
    remembered: Optional[dict] = None  # what the settings know of its archive
    archive_id: Optional[str] = None  # None if there is none, or it can't be read
    trouble: Optional[BadStore] = None
    problem: Optional[dict] = None  # the remembered one, if it is still there
    shares_with: Optional[str] = None  # another game in the same install folder
    is_leftover: bool = False
    is_elsewhere: bool = False  # a leftover of a game that another library has
    is_readable: bool = True  # Steam's app manifest

    @property
    def name(self) -> str:
        return self.game.name

    @property
    def has_archive(self) -> bool:
        return self.state is not State.NONE

    @property
    def updated(self) -> bool:
        """Whether Steam has replaced a part that was compressed.

        A part that was added, such as a DLC, has no compressed files.
        """
        depots = self.remembered and self.remembered["depots"]
        return (
            depots is not None
            and self.has_archive
            and self.is_readable
            and not self.is_leftover
            and any(depot not in as_list(self.game.depots) for depot in depots)
        )

    def has_problem(self, kind: str) -> bool:
        return self.problem is not None and self.problem["kind"] == kind


@dataclass(frozen=True)
class Away:
    """A game whose compressed files are not found."""

    notes: dict
    reason: str
    can_forget: bool = True


@dataclass(frozen=True)
class Survey:
    games: dict  # app id -> Found
    leftovers: list  # of Found
    away: dict  # app id -> Away, for those that are in neither of the two
    archives: list  # every Found with an archive, also one that games leaves out


def as_list(depots: Iterable) -> list:
    return [list(depot) for depot in depots]


def look_at_store(game: Game) -> tuple:
    """(state, trouble, archive id) of a game's store.

    The state is None if ShrinkRay can't work with it, and trouble tells why. The
    id is None if there is no archive, or if nobody can tell which one it is.
    """
    store = Store(store_dir(game))
    archive_id = None
    try:
        state = inspect(store.path)
        if state in WAY_BACK:
            archive_id = store.read_manifest_of(game)["id"]
        return state, None, archive_id
    except BadStore as error:
        trouble = error
    except (EngineError, OSError):
        return State.UNAVAILABLE, None, None
    # A newer version may write its journal in another way, too. And a restore
    # may have ended just now.
    try:
        manifest = store.read_manifest()
        if manifest["appid"] == game.appid:
            archive_id = manifest["id"]
    except NewerStore as error:
        trouble = error
    except (EngineError, OSError):
        if not os.path.lexists(store.path):
            return State.NONE, None, None
    return None, trouble, archive_id


def state_of(game: Game) -> Optional[State]:
    return look_at_store(game)[0]


def file_marks(game: Game, paths: Iterable) -> dict:
    """How the files at these paths look, to know them again: path -> mark.

    A mark is None if nothing is there, and empty for what is no path inside the
    game's folder any more, such as one behind a link.
    """
    marks = {}
    for path in list(paths)[:MARKED_FILES]:
        try:
            info = os.lstat(resolve_inside(game.install_dir, path))
            marks[path] = [info.st_size, info.st_mtime_ns]
        except UnsafePath:
            marks[path] = []
        except OSError:
            marks[path] = None
    return marks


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
        if (Path(found.game.library) / "steamapps").is_dir():
            return messages.unreadable(name)
        return messages.unavailable(name)
    if not found.is_readable:
        return messages.explain(AppManifestUnreadable(), name, call)
    if is_running:
        return messages.running(name)
    if isinstance(found.trouble, (NewerStore, OtherFolder)):
        return messages.explain(found.trouble, name, call)
    if call == "delete":
        if not found.has_archive:
            return messages.no_archive(name)
        if _may_be_deleted(found):
            return None
        refusal = refusal_of(WAY_BACK[state], found, is_running)
        return refusal or messages.keep_archive(name, state)
    if found.is_leftover:
        if found.is_elsewhere:
            return messages.left_elsewhere(name)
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
            return messages.updated_unfinished(name, state)
        if found.shares_with is not None:
            return messages.shared_folder(name, found.shares_with)
    return refusal


def _may_be_deleted(found: Found) -> bool:
    """Whether an archive is of no use, or the user has a reason to give it up.

    After a restore that met damaged parts, every file is back that can be. What
    is left of the archive is about the others. That was the look at the parts;
    another one would mean to read them all again. If a compression met them, the
    good parts are still the only copy of their files.
    """
    return (
        found.is_leftover
        or found.state is None
        or found.updated
        or found.has_problem("conflict")
        or (found.has_problem("damaged") and found.state is State.RESTORING)
    )


# Reading the drives


def survey(steam_root: Path, remembered: list, log: logging.Logger) -> Survey:
    """Every game that Steam has, and everything that is compressed.

    remembered is what the settings know, as Settings.games gives it.
    """
    every = []
    read, failed = set(), set()  # real paths of the libraries
    for library in libraries_of(steam_root, remembered, log):
        place = os.path.realpath(library)
        try:
            every += _found_in(library, *_look_at(library), remembered)
            read.add(place)
        except EngineError as error:
            log.warning("the library %r was not read: %r", library, error)
            if not isinstance(error, LibraryMissing):
                failed.add(place)

    archives = _with_notes([each for each in every if each.has_archive], remembered)
    others = [each for each in every if not each.has_archive]
    games = {}
    # Steam has a game in one library. With the card of another Deck, it can be in
    # two. Then the one with compressed files needs the attention.
    for found in (*archives, *others):
        if not found.is_leftover:
            games.setdefault(found.game.appid, found)
    leftovers = [
        replace(each, is_elsewhere=each.game.appid in games)
        for each in archives
        if each.is_leftover
    ]

    shown = {*games, *(each.game.appid for each in leftovers)}
    ranked = {}  # app id -> [(rank, Away)]
    for notes in remembered:
        if notes["appid"] in shown:
            continue
        name, place = notes["name"], os.path.realpath(notes["library"])
        if place in read:
            rank, found = 2, Away(notes, messages.not_found(name))
        elif place in failed or _refuses(place):
            # Its archive is probably still there.
            rank, found = 0, Away(notes, messages.unreadable(name), can_forget=False)
        else:
            rank, found = 1, Away(notes, messages.away(name))
        ranked.setdefault(notes["appid"], []).append((rank, found))
    # Where nothing was found, there may never be anything again. Such old notes
    # must not hide a drive that only has to be put back.
    away = {
        appid: min(every, key=lambda each: each[0])[1]
        for appid, every in ranked.items()
    }
    return Survey(_with_shared_folders(games), leftovers, away, archives)


def _refuses(library: str) -> bool:
    """Whether a library may be there, though it can't be looked at."""
    try:
        os.stat(os.path.join(library, "steamapps"))
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return False


def _found_in(
    library: Path, scan: LibraryScan, stored: list, remembered: list
) -> list:
    """What is in one library, without what the settings know of it."""
    every = []
    for game in scan.games:
        state, trouble, archive_id = State.NONE, None, None
        if game.appid in stored:
            state, trouble, archive_id = look_at_store(game)
        every.append(Found(game, state, archive_id=archive_id, trouble=trouble))
    for appid in set(stored) - {game.appid for game in scan.games}:
        game = _stored_game(library, appid, remembered)
        state, trouble, archive_id = look_at_store(game)
        found = Found(game, state, archive_id=archive_id, trouble=trouble)
        if state is State.NONE:
            continue
        if appid not in scan.listed:
            every.append(replace(found, is_leftover=True))
        elif appid in scan.unreadable:
            every.append(replace(found, is_readable=False))
    return every


def libraries_of(steam_root: Path, remembered: list, log: logging.Logger) -> list:
    """Steam's libraries, and those of the settings.

    Steam's own list can be half written at this moment.
    """
    try:
        libraries = find_libraries(steam_root)
    except EngineError as error:
        log.warning("the list of libraries can't be read: %r", error)
        libraries = []
    places = {os.path.realpath(library): library for library in libraries}
    for notes in remembered:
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


def _with_notes(archives: list, remembered: list) -> list:
    """Give each archive the notes about it, wherever its drive is mounted."""
    by_id = {notes["id"]: notes for notes in remembered}
    count = Counter(found.archive_id for found in archives)
    every = []
    for found in archives:
        notes = by_id.get(found.archive_id)
        if notes is not None:
            problem = _problem_now(found, notes)
            if problem and not is_at(notes, found.game):
                # If a drive was copied, only one of the two had the problem. The
                # other can be out. Then only a conflict can be checked.
                if problem["kind"] == "damaged" or count[found.archive_id] > 1:
                    problem = None
            found = replace(found, remembered=notes, problem=problem)
        every.append(found)
    return every


def is_at(notes: dict, game: Game) -> bool:
    return notes["library"] == os.path.realpath(game.library)


def _problem_now(found: Found, notes: dict) -> Optional[dict]:
    """The remembered problem, unless it was solved by hand since then.

    Files are in the way as long as one that was is still there, unchanged. If
    others came, only a job can tell what they are.
    """
    problem = notes["problem"]
    if problem and problem["kind"] == "conflict":
        now = file_marks(found.game, problem["files"])
        if not any(
            mark is not None and now.get(path) == mark
            for path, mark in problem["files"].items()
        ):
            return None
    return problem


def _stored_game(library: Path, appid: int, remembered: list) -> Game:
    """A game that Steam can't tell about, from what ShrinkRay knows of it."""
    common = library / "steamapps" / "common"
    names = [notes["name"] for notes in remembered if notes["appid"] == appid]
    name = names[0] if names else f"game {appid}"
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
        "library": str(found.game.library),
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
        "can_forget": False,
        "updated": found.updated,
        "problem": None,
        "reason": _reason(found, refusals),
        "restore_needs": None,
        "restore_seconds": None,
        "free": free,
    }
    if found.has_problem("conflict") or found.has_problem("damaged"):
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
        # It is about a whole restore, not about the rest of an interrupted one.
        if found.state is State.PACKED and found.remembered and not found.is_leftover:
            entry["restore_seconds"] = found.remembered["restore_seconds"]
    return entry


def mark_occupied(entry: dict, state: str) -> None:
    entry["state"] = state
    entry["reason"] = None
    for call in ("compress", "restore", "resume", "undo", "delete", "forget"):
        entry[f"can_{call}"] = False


def saved_bytes(store: Store) -> int:
    original = sum(file["size"] for file in store.read_manifest()["files"])
    verified = store.verified().values()
    return original - sum(event["compressed_size"] for event in verified)


def _state_name(found: Found) -> str:
    if isinstance(found.trouble, (NewerStore, OtherFolder)):
        return "blocked"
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
    """What to tell about a game in the list."""
    name, state, problem = found.name, found.state, found.problem
    if state is State.NONE:
        return refusals["compress"]
    texts = []
    if state in WAY_BACK and found.is_readable and not found.is_leftover:
        is_unfinished = state in UNFINISHED
        if problem and (is_unfinished or problem["kind"] != "stopped"):
            texts.append(problem["message"])
            if problem["kind"] == "stopped":
                texts.append(messages.outcome(name, state))
        elif is_unfinished:
            texts.append(messages.interrupted(name, state))
    texts.append(what_to_do(found, refusals, problem))
    return " ".join(filter(None, texts)) or None


def advice(found: Found, is_running: bool, problem: Optional[dict]) -> Optional[str]:
    """What to do about a game after a job that ended with this problem."""
    calls = ("decompress", "resume", "undo")
    refusals = {call: refusal_of(call, found, is_running) for call in calls}
    return what_to_do(found, refusals, problem)


def what_to_do(
    found: Found, refusals: dict, problem: Optional[dict]
) -> Optional[str]:
    """This only names buttons that work now."""
    state = found.state
    if state is State.NONE:
        return None
    if found.is_leftover or state not in WAY_BACK:
        return refusals["decompress"]
    refusal = refusals[WAY_BACK[state]]
    if refusal:
        return refusal
    kind = problem and problem["kind"]
    if kind == "conflict":
        return messages.settle_conflict(state)
    if kind == "damaged" and state is State.RESTORING:
        return messages.settle_damage(problem["again"])
    if found.updated:
        return messages.updated(found.name, state)
    if kind == "unreadable":
        return messages.get_the_rest(state)
    if state in UNFINISHED:
        return messages.go_on(state, refusals["resume"] is None)
    return None


def away_entry(away: Away) -> dict:
    name = away.notes["name"]
    return {
        "appid": away.notes["appid"],
        "name": name,
        "library": away.notes["library"],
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
        "can_forget": away.can_forget,
        "updated": False,
        "problem": None,
        "reason": away.reason,
        "restore_needs": None,
        "restore_seconds": None,
        "free": None,
    }


def free_space(library: Path) -> Optional[int]:
    try:
        return shutil.disk_usage(library).free
    except OSError:
        return None

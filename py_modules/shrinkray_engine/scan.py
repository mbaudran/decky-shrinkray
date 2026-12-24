"""Finding Steam's games, and choosing which of their files may be compressed.

A save must never be taken for a game file. So a file is only chosen if Steam's
own list of the game's files has it, with exactly its size and content. That
takes two steps:

1. candidate_files compares names and sizes. It is quick, and enough for an
   estimate.
2. check_files reads the candidates and compares their content. pack only gets
   what it lets through, and refuses a file that was touched since then.

Whatever is in doubt is left alone, and the rest of the game is still
compressed. What Steam's files say is only ever compared with what is found in
the game's folder. No path from them is opened.
"""

import hashlib
import os
import re
import stat
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional

from .control import Progress, ShouldStop, StopCheck, Stopped
from .depot import FOLDER, SYMLINK, USER_SETTINGS, DepotFile, read_depot_list
from .manifest import Piece
from .model import (
    AppManifestUnreadable,
    DepotListUnreadable,
    FileEntry,
    Game,
    LibraryMissing,
    SourceChanged,
    UnsafePath,
    UnsupportedDrive,
)
from .pack import Originals
from .paths import install_folder, is_plain_name
from .store import Store, only_engine_errors, store_dir
from .vdf import BadVdf, read_vdf

MIN_SIZE = 1 << 20  # smaller files save little, and many saves are small

APP_MANIFEST = re.compile(r"appmanifest_([1-9][0-9]{0,19})\.acf")
DIGITS = re.compile(r"[0-9]{1,20}")
# Proton and the runtimes, which games need. Steam lists them like games.
TOOL_NAME = re.compile(
    r"Proton (\d|Experimental|Hotfix|Next|EasyAntiCheat|BattlEye|Voice)"
    r"|Steam ?Linux ?Runtime|Steamworks "
)
TOOL_FOLDER = re.compile(r"Proton (\d|- )|SteamLinuxRuntime|Steamworks Shared")

MOUNTS = Path("/proc/self/mountinfo")
# fuseblk is what the older drivers of exFAT and NTFS are listed as.
COARSE_TIMES = {"exfat", "exfat-fuse", "ntfs", "ntfs3", "ntfs-3g", "vfat", "msdos"}

FILES_AT_ONCE = 4  # one thread can't hash as fast as a good drive reads


@dataclass(frozen=True)
class Candidates:
    files: list  # FileEntry, sorted by path
    missing_lists: list  # ids of the depots whose files Steam can't tell


# Libraries and games


@only_engine_errors()
def find_libraries(steam_root: Path) -> list[Path]:
    """Steam's libraries that are there now, its own folder first."""
    steam_root = Path(steam_root)
    paths = [steam_root]
    listed = _read_block(steam_root / "steamapps/libraryfolders.vdf", "libraryfolders")
    for entry in listed.values():
        path = entry.get("path") if isinstance(entry, dict) else None
        if isinstance(path, str) and os.path.isabs(path) and "\0" not in path:
            paths.append(Path(path))
    libraries = {}
    for path in paths:
        if os.path.isdir(path / "steamapps"):
            libraries.setdefault(os.path.realpath(path), path)
    return list(libraries.values())


@dataclass(frozen=True)
class LibraryScan:
    games: list  # as find_games gives them
    listed: frozenset  # every app id with an app manifest: these are not uninstalled
    unreadable: frozenset  # those whose app manifest makes no sense right now


def find_games(library: Path) -> list[Game]:
    """The games Steam has in a library, by app id. Proton and the like are not.

    One whose app manifest is damaged, or whose install folder is not plainly in
    steamapps/common, is left out.
    """
    return scan_library(library).games


@only_engine_errors()
def scan_library(library: Path) -> LibraryScan:
    """find_games, and what else is needed to tell if a game was uninstalled.

    Steam writes app manifests at any time, so one can be unreadable for a
    moment. Such a game is still listed.
    """
    library = Path(library)
    try:
        names = os.listdir(library / "steamapps")
    except (FileNotFoundError, NotADirectoryError) as error:
        raise _library_missing(library) from error
    games = []
    listed = set()
    unreadable = set()
    for match in filter(None, map(APP_MANIFEST.fullmatch, names)):
        appid = int(match[1])
        listed.add(appid)
        try:
            game = _game(library, appid)
        except AppManifestUnreadable:
            unreadable.add(appid)
        else:
            if game is not None:
                games.append(game)
    if not os.path.isdir(library / "steamapps"):
        raise _library_missing(library)
    games.sort(key=lambda game: game.appid)
    return LibraryScan(games, frozenset(listed), frozenset(unreadable))


@only_engine_errors()
def read_game(library: Path, appid: int) -> Optional[Game]:
    """One game as Steam has it now, or None if Steam has no such game there.

    Raises AppManifestUnreadable if that can't be told at the moment.
    """
    library = Path(library)
    path = _app_manifest(library, appid)
    is_listed = os.path.lexists(path)
    if not os.path.isdir(library / "steamapps"):
        raise _library_missing(library)
    return _game(library, appid) if is_listed else None


def _library_missing(library: Path) -> LibraryMissing:
    return LibraryMissing(f"the Steam library {library} is not available")


def _app_manifest(library: Path, appid: int) -> Path:
    return library / "steamapps" / f"appmanifest_{appid}.acf"


def _game(library: Path, appid: int) -> Optional[Game]:
    """What an app manifest tells, or None for Proton and the like."""
    state = _read_block(_app_manifest(library, appid), "appstate")
    name = state.get("name")
    folder = state.get("installdir")
    if (
        _number(state.get("appid")) != appid
        or not isinstance(name, str)
        or not is_plain_name(folder)
    ):
        raise AppManifestUnreadable(f"the app manifest of {appid} makes no sense")
    if TOOL_NAME.match(name) or TOOL_FOLDER.match(folder):
        return None
    return Game(
        appid=appid,
        name=name,
        library=library,
        install_dir=library / "steamapps" / "common" / folder,
        last_updated=_number(state.get("lastupdated")),
        size=_number(state.get("sizeondisk")),
        state_flags=_number(state.get("stateflags")),
        depots=_depots(state.get("installeddepots")),
    )


def _read_block(path: Path, name: str) -> dict:
    """What one of Steam's text files has under a name. {} if it is no use."""
    try:
        block = read_vdf(path).get(name)
    except (OSError, BadVdf):
        return {}
    return block if isinstance(block, dict) else {}


def _number(value) -> int:
    """0 for anything that is not a plain number."""
    if isinstance(value, str) and DIGITS.fullmatch(value):
        return int(value)
    return 0


def _depots(installed) -> tuple:
    """An unusable manifest id becomes 0, so that its list counts as missing."""
    if not isinstance(installed, dict):
        return ()
    return tuple(
        sorted(
            (
                _number(depot),
                _number(entry.get("manifest")) if isinstance(entry, dict) else 0,
            )
            for depot, entry in installed.items()
            if _number(depot)
        )
    )


# Candidates


@only_engine_errors()
def candidate_files(game: Game, steam_root: Path) -> Candidates:
    """The files that Steam lists with the size they have.

    Their content is not looked at: check_files has to do that before pack.
    """
    folder = install_folder(game)
    _refuse_coarse_times(folder)
    listed, missing_lists = _listed_files(game, Path(steam_root))
    files = []
    for key, paths in _find(folder, listed).items():
        # With two spellings, there is no telling which one is Steam's.
        if len(paths) == 1:
            file = _candidate(folder, paths[0], listed[key])
            if file is not None:
                files.append(file)
    install_folder(game)  # or a card that was taken out looks like a small game
    return Candidates(sorted(files, key=lambda file: file.path), missing_lists)


def _listed_files(game: Game, steam_root: Path) -> tuple:
    """(what Steam lists for each path that may be chosen, depots without a list).

    The paths are keys as _key gives them.
    """
    listed = {}
    protected = set()
    missing = []
    for depot, manifest in game.depots:
        files = _depot_list(game, steam_root, f"{depot}_{manifest}.manifest")
        if files is None:
            missing.append(depot)
            continue
        for file in files:
            if file.flags & USER_SETTINGS:
                protected.add(_key(file.path))
            elif (
                not file.flags & (FOLDER | SYMLINK)
                and file.size >= MIN_SIZE
                and file.sha1
            ):
                listed.setdefault(_key(file.path), []).append(file)
    for key in protected:
        listed.pop(key, None)
    return listed, missing


def _depot_list(game: Game, steam_root: Path, name: str) -> Optional[list]:
    for place in (steam_root, Path(game.library)):
        with suppress(DepotListUnreadable):
            return read_depot_list(place / "depotcache" / name)
    return None


def _key(path: str) -> str:
    """The same for all spellings that differ only by case.

    Steam can put files of two depots in one folder, though one of them spells
    it in another way.
    """
    return path.casefold()


def _find(folder: Path, listed: dict) -> dict:
    """Map each listed key to the paths in the game's folder that have it."""
    found = {}

    def failed(error: OSError) -> None:
        if not isinstance(error, (FileNotFoundError, PermissionError)):
            raise error

    for parent, _, names in os.walk(folder, onerror=failed):
        inside = "" if parent == str(folder) else os.path.relpath(parent, folder) + "/"
        for name in names:
            key = _key(inside + name)
            if key in listed:
                found.setdefault(key, []).append(inside + name)
    return found


def _candidate(folder: Path, path: str, listed: list[DepotFile]) -> Optional[FileEntry]:
    try:
        info = os.lstat(folder / path)
    except (FileNotFoundError, PermissionError):
        return None
    sha1s = {file.sha1 for file in listed if file.size == info.st_size}
    if not sha1s or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return None
    return FileEntry(
        path,
        info.st_size,
        stat.S_IMODE(info.st_mode),
        info.st_mtime_ns,
        tuple(sorted(sha1s)),
    )


def _refuse_coarse_times(folder: Path) -> None:
    """Raise UnsupportedDrive where a changed file could keep its time.

    folder is the game's own. The library can be on another drive, if one of
    the folders in between is a link or a mount.
    """
    kind = _file_system(folder)
    driver, _, detail = kind.partition(".")
    if driver == "fuseblk" or COARSE_TIMES & {driver, detail}:
        raise UnsupportedDrive(
            f"the game's folder {folder} is on a drive formatted as exFAT or NTFS, "
            f"or something like them ({kind}). Such a drive doesn't record exactly "
            "enough when a file was changed, so games on it can't be compressed "
            "safely"
        )


def _file_system(path: Path) -> str:
    """The type of the file system that holds a path, or "" if it is not known.

    On btrfs, a file's device is not the one in the table, so that is "" too.
    """
    device = os.stat(path).st_dev
    wanted = f"{os.major(device)}:{os.minor(device)}"
    try:
        table = MOUNTS.read_text("utf-8", "surrogateescape")
    except OSError:
        return ""
    for line in table.splitlines():
        # number, parent, device, ..., "-", type, source, options
        mount, _, rest = line.partition(" - ")
        if rest and mount.split(" ")[2:3] == [wanted]:
            return rest.split(" ")[0]
    return ""


# The check


@only_engine_errors()
def check_files(
    game: Game,
    files: list[FileEntry],
    progress: Progress,
    should_stop: ShouldStop,
) -> Optional[list[FileEntry]]:
    """The files whose content is what Steam lists, or None when stopped.

    files comes from candidate_files. What this returns is for pack. progress
    and should_stop work as control.py tells.

    A file that differs, changed meanwhile, or may not be read is left out.
    """
    with Store(store_dir(game)).lock():
        folder = install_folder(game)
        _refuse_coarse_times(folder)
        try:
            checked = _check_all(folder, files, progress, StopCheck(should_stop))
        except Stopped:
            return None
        install_folder(game)  # or without its card, no file would be left
    return [checked[file] for file in files if file in checked]


def _check_all(folder: Path, files: list, progress: Progress, stop: StopCheck) -> dict:
    """Map each file that is as Steam lists it to its entry for pack.

    A few files are read at once, each block when this thread asks for it. So
    while progress blocks, or after a stop, only what is under way is read.
    """
    originals = Originals(folder)
    checked = {}
    total = sum(file.size for file in files)
    done = 0
    waiting = iter(files)
    running = deque()

    def go_on(content: "_Content") -> None:
        running.append((content, threads.submit(content.read_block)))

    stop.now()
    try:
        with ThreadPoolExecutor(FILES_AT_ONCE) as threads:
            while True:
                while len(running) < FILES_AT_ONCE and (file := next(waiting, None)):
                    go_on(_Content(originals, file))
                if not running:
                    return checked
                content, block = running.popleft()
                try:
                    count = block.result()
                except (SourceChanged, UnsafePath, PermissionError):
                    count = content.left  # nothing more of this file
                else:
                    if count:
                        go_on(content)
                    elif content.is_listed():
                        checked[content.file] = content.entry()
                if count:
                    content.left -= count
                    done += count
                    progress(done, total)
                    stop.worked(count)
    finally:
        # The threads have ended. Python would close the files too, but not while
        # someone holds the error, and an open file keeps a card from being ejected.
        for content, _ in running:
            content.close()


class _Content:
    """One file that is being hashed. Only one thread at a time may use it."""

    def __init__(self, originals: Originals, file: FileEntry):
        self.file = file
        self.left = file.size  # bytes that progress was not told about
        self.originals = originals
        self.piece = Piece(vars(file), 0, file.size)
        self.blocks = originals.read(self.piece)
        self.sha1 = hashlib.sha1(usedforsecurity=False)

    def read_block(self) -> int:
        """Hash the next block, and return its size, or 0 after the last one.

        Raises SourceChanged if the file was touched while it was read.
        """
        block = next(self.blocks, None)
        if block is None:
            self.originals.check_unchanged(self.piece)
            return 0
        self.sha1.update(block)
        return len(block)

    def close(self) -> None:
        with suppress(OSError):
            self.blocks.close()

    def is_listed(self) -> bool:
        return self.sha1.hexdigest() in self.file.sha1s

    def entry(self) -> FileEntry:
        """The entry with what shows that the file was touched after this."""
        _, inode, _, _, ctime_ns = self.originals.seen[self.file.path, 0]
        return replace(self.file, inode=inode, ctime_ns=ctime_ns)

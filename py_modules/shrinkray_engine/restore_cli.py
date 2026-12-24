"""What restore.sh runs: restore one game, and tell the user about it.

It runs from inside the store that it deletes at the end. So everything it uses
is imported here, before the work begins.

The plugin may be gone, or may be working on the same game: this takes the same
lock, and holds it from the first look to the end.
"""

import os
import shutil
import signal
import sys
import tempfile
import threading
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Iterator, Optional

from .kit import printable
from .manifest import is_count
from .methods import METHODS
from .model import (
    BadStore,
    Busy,
    Conflict,
    Damaged,
    DriveError,
    EngineError,
    Game,
    LibraryMissing,
    NewerStore,
    NoSpace,
    SourceChanged,
    ToolMissing,
    UnsafePath,
)
from .recover import State, inspect, restore_locked
from .space import space_needed
from .store import RESTORE_KIT, Store, only_engine_errors

DONE = 0
FAILED = 1
STOPPED = 130  # what a shell gives for a program that Ctrl+C ended

STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

VERIFY = (
    'In Steam, open the game\'s Properties, then Installed Files, and choose '
    '"Verify integrity of game files".'
)


def main(kit: str) -> int:
    """Restore the game whose store holds this kit. Returns the exit status."""
    _open_closed_streams()
    store = Store(Path(kit).parent)
    if not _is_in_place(Path(kit)):
        say(
            "This restore-kit folder is not where ShrinkRay put it, so it can't "
            "tell which game to restore. Nothing was changed."
        )
        return FAILED
    kept = []
    try:
        with only_engine_errors():
            _refuse_root(store)
            with store.lock():
                return _restore(store, Path(kit) / "bin", kept)
    except EngineError as error:
        _list_kept(kept)
        say(explain(error, _game_folder(store)))
    except Exception as error:
        _list_kept(kept)
        say(
            f"Something unexpected went wrong: {type(error).__name__}: "
            f"{printable(str(error))}\n"
            "What was not restored is still compressed. Start this again. If it "
            "goes wrong again, report it to ShrinkRay."
        )
    return FAILED


def _restore(store: Store, bundled: Path, kept: list) -> int:
    state = inspect(store.path)
    if state is State.UNAVAILABLE:
        raise LibraryMissing("the Steam library is gone")
    if state is State.NONE:
        say("There is nothing to restore here. Nothing was changed.")
        return DONE
    manifest = store.read_manifest()
    game = _game(store, manifest)
    name = printable(game.name)
    needed = space_needed(store)
    free = shutil.disk_usage(store.path).free
    say(
        f"This restores {name}.\n"
        f"It needs {size(needed, up=True)} of free space on this drive. "
        f"{size(free)} is free.\n"
        "Close the game first. If Steam is updating it, wait until that is done."
    )
    if not _user_agrees():
        say("\nNothing was changed.")
        return STOPPED
    stop = StopRequest()
    stop.listen()
    progress = ProgressLine()
    try:
        with runnable_tools(bundled, METHODS[manifest["method"]].tool, game.appid) as (
            bin_dir
        ):
            completed = restore_locked(
                store, game, bin_dir, progress, stop.asked.is_set, kept.append
            )
    finally:
        progress.end()
    _list_kept(kept)
    if not completed:
        say(
            "Stopped. Nothing is lost. Start this again to go on with the restore.\n"
            "Until it is done, files of the game may be missing."
        )
        return STOPPED
    if kept:
        say(
            f"Done. Everything else of {name} is restored. Its files may be from "
            f"different versions of the game. Before you play: {VERIFY}"
        )
    else:
        say(
            f"Done. {name} is restored.\n"
            f"If Steam updated the game while it was compressed: {VERIFY}"
        )
    return DONE


def _is_in_place(kit: Path) -> bool:
    store = kit.parent
    return (
        kit.name == RESTORE_KIT
        and store.name.isascii()
        and store.name.isdigit()
        and store.parent.name == ".shrinkray"
        and store.parent.parent.name == "steamapps"
    )


def _game(store: Store, manifest: dict) -> Game:
    library = store.path.parent.parent.parent
    folder = library / "steamapps" / "common" / manifest["install_dir"]
    return Game(int(store.path.name), manifest["name"], library, folder, 0, 0)


def _game_folder(store: Store) -> str:
    """Where the game's files belong, for a message."""
    try:
        return printable(str(_game(store, store.read_manifest()).install_dir))
    except (EngineError, OSError):
        return "steamapps/common"


def _refuse_root(store: Store) -> None:
    """Root would own the restored files, and Steam could not update them."""
    if os.geteuid() == 0 and os.stat(store.path).st_uid != 0:
        raise StartedAsRoot


class StartedAsRoot(EngineError):
    """The script was started with sudo."""


# What the user reads


def say(text: str, end: str = "\n") -> None:
    """Write to the terminal. It is no error if nobody can see it any more."""
    rest = memoryview((text + end).encode("utf-8", "replace"))
    with suppress(OSError):
        while rest:
            rest = rest[os.write(1, rest) :]


def size(count: int, up: bool = False) -> str:
    """A number of bytes for people. Rounded down, or up for what is needed."""
    unit, name = (10**9, "GB") if count >= 10**9 else (10**6, "MB")
    tenths = count * 10 // unit
    if up and tenths * unit < count * 10:
        tenths += 1
    return f"{tenths // 10}.{tenths % 10} {name}"


def explain(error: EngineError, folder: str) -> str:
    """What went wrong, and what to do next."""
    if isinstance(error, StartedAsRoot):
        return (
            "Don't start this with sudo or as root: Steam could not change the "
            "restored files. Start it as yourself. Nothing was changed."
        )
    if isinstance(error, LibraryMissing):
        return (
            "The drive with this game is gone. Put it back, then start this again. "
            "Don't format the drive: the game's files are on it."
        )
    if isinstance(error, Busy):
        return (
            "ShrinkRay is working on this game right now, here or in another "
            "window. Wait until it is done, then start this again."
        )
    if isinstance(error, NoSpace):
        text = "Not enough free space on this drive."
        if is_count(error.needed) and is_count(error.free):
            text += (
                f" The restore needs {size(error.needed, up=True)}, and "
                f"{size(error.free)} is free."
            )
        return (
            f"{text}\nMove or delete something else on the drive, then start this "
            "again. Nothing is lost."
        )
    if isinstance(error, Conflict):
        return (
            f"{_listed('Other files are where the game files belong:', error.paths)}\n"
            f"They are in {folder}\n"
            "Nothing was overwritten. Move these files to a place outside the "
            "game's folder, then start this again. If Steam updated the game "
            "while it was compressed, these are newer files, and the restored "
            "ones will be older. So once the restore is done, and before you "
            f"play: {VERIFY}"
        )
    if isinstance(error, SourceChanged):
        return (
            f"This file changed during the restore: {printable(error.path)}\n"
            "Close the game, wait until Steam is done with it, then start this "
            "again. If Steam was updating the game, some files may be older than "
            f"others. So once the restore is done, and before you play: {VERIFY}"
        )
    if isinstance(error, Damaged):
        heading = "Some compressed files can't be read. These files are not back:"
        return (
            f"{_listed(heading, error.files)}\n"
            "All others are. Start this again, as it may have been a passing "
            "fault. If it says the same, let Steam download the missing files. "
            f"{VERIFY} Then start this once more."
        )
    if isinstance(error, NewerStore):
        return (
            "This game was compressed by a newer ShrinkRay than this script is from. "
            "Update ShrinkRay, and restore the game from there. Nothing is lost."
        )
    if isinstance(error, BadStore):
        return (
            "ShrinkRay's notes about this game are damaged, so it can't be "
            f"restored from here. Let Steam download the missing files. {VERIFY}"
        )
    if isinstance(error, ToolMissing):
        return (
            f"A program that this needs can't be used: {printable(str(error))}.\n"
            "Install it, or reinstall ShrinkRay and restore the game from there. "
            "Nothing is lost."
        )
    if isinstance(error, UnsafePath):
        return (
            f"Something is wrong with the game's folder: {printable(str(error))}\n"
            f"It should be a normal folder: {folder}\n"
            "If you replaced it or a folder in it with a link, undo that, then "
            "start this again."
        )
    if isinstance(error, DriveError):
        return (
            f"The drive refused something: {printable(str(error.__cause__))}\n"
            "Check that the drive is in place and not write-protected, then start "
            "this again. What was not restored is still compressed."
        )
    return (
        f"The game could not be restored: {printable(str(error))}\n"
        "Start this again. What was not restored is still compressed."
    )


def _listed(heading: str, paths: list) -> str:
    return "\n".join([heading, *(f"  {printable(path)}" for path in paths)])


def _list_kept(kept: list) -> None:
    if kept:
        heading = (
            "These files were kept as they are. They are not the ones that were "
            "compressed, and those can't be given back:"
        )
        say(_listed(heading, kept))


class ProgressLine:
    """One line that changes in a terminal, and few lines anywhere else."""

    def __init__(self) -> None:
        self.in_terminal = os.isatty(1)
        self.shown: Optional[int] = None

    def __call__(self, done: int, total: int) -> None:
        percent = min(100, done * 100 // total)
        if not self.in_terminal:
            percent -= percent % 10
        if percent == self.shown:
            return
        self.shown = percent
        line = f"{percent:3}% of {size(total)}"
        if self.in_terminal:
            say(f"\r{line}", end="")
        else:
            say(line)

    def end(self) -> None:
        if self.in_terminal and self.shown is not None:
            say("")


# Starting and stopping


def _open_closed_streams() -> None:
    """Or the next opened file, such as a game file, would get what is said."""
    for fd in (0, 1, 2):
        try:
            os.fstat(fd)
        except OSError:
            os.open(os.devnull, os.O_RDWR)  # takes the lowest free number


def _user_agrees() -> bool:
    """Wait for Enter, if somebody is there to press it."""
    if not (os.isatty(0) and os.isatty(1)):
        return True
    signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        say("To start, press Enter. To leave everything as it is, press Ctrl+C.")
        return sys.stdin.readline() != ""
    except KeyboardInterrupt:
        return False
    finally:
        signal.signal(signal.SIGINT, signal.SIG_DFL)


class StopRequest:
    """Turns Ctrl+C, or a closed window, into a safe stop.

    The signals are blocked and a thread waits for them. A decompressor runs in
    a session of its own (methods.py), so that Ctrl+C, which a terminal sends to
    every program in it, can't end one and make a good chunk look damaged.
    """

    def __init__(self) -> None:
        self.asked = threading.Event()

    def listen(self) -> None:
        signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
        threading.Thread(target=self._wait, daemon=True).start()

    def _wait(self) -> None:
        signal.sigwait(STOP_SIGNALS)
        self.asked.set()
        say("\nStopping safely. This can take a moment.")
        while True:  # a signal that nobody waits for would get no answer
            signal.sigwait(STOP_SIGNALS)
            say("\nStill stopping. Please wait.")


@contextmanager
def runnable_tools(bundled: Path, tool: str, appid: int) -> Iterator[Path]:
    """The folder of the bundled tool, or of a copy that can be run.

    Nothing can be run from a drive that is mounted noexec. Then the tool is
    copied to the system's drive for as long as the restore takes.
    """
    source = bundled / tool
    if shutil.which(tool) or not source.is_file() or os.access(source, os.X_OK):
        yield bundled
        return
    copy = _runnable_copy(source, f"shrinkray-{appid}-")
    try:
        yield copy or bundled
    finally:
        if copy is not None:
            shutil.rmtree(copy, ignore_errors=True)


def _runnable_copy(source: Path, prefix: str) -> Optional[Path]:
    """A new folder with a copy of a tool, in a place where it can be run."""
    for place in ("/tmp", "/var/tmp", os.environ.get("HOME", "/tmp")):
        with suppress(OSError):
            folder = Path(tempfile.mkdtemp(prefix=prefix, dir=place))
            with suppress(OSError):
                copy = Path(shutil.copyfile(source, folder / source.name))
                copy.chmod(0o700)
                if os.access(copy, os.X_OK):
                    return folder
            shutil.rmtree(folder, ignore_errors=True)
    return None

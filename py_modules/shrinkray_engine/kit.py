"""The restore kit: a folder in the store that restores the game by itself.

    <library>/steamapps/.shrinkray/<appid>/restore-kit/
        restore.sh           what the user starts
        README.txt           what this is, and how to start it
        shrinkray_engine/    this engine, without what finds games and chooses
                             files; restore_cli.py is what restore.sh runs
        bin/                 the compression tool of this game, if it is bundled

It is for a user whose plugin or Decky is gone. It only has to restore this one
game, so it brings the one tool that the game's method needs.

A new kit is written under a temporary name, flushed, and then given its real
name. So a kit that has its name is whole, and one that is not whole goes with
the other unfinished files.
"""

import os
import re
import shutil
import stat
from pathlib import Path
from typing import Optional

from .methods import METHODS
from .paths import fsync_folder
from .store import RESTORE_KIT, Store, only_engine_errors

ENGINE = Path(__file__).parent
NOT_FOR_THE_KIT = ("depot.py", "scan.py", "vdf.py")  # they only choose files
BLOCK_ON_DRIVE = 4096  # what a file takes at least, on the usual file systems

# Everything is in one { } block, which the shell reads whole before it runs any
# of it, and exec never comes back. So it does not matter that the restore
# deletes this file. The options of python3: -I and -S keep out modules from the
# current folder, the environment and the user, -B writes no __pycache__.
RESTORE_SH = """\
#!/usr/bin/env bash
# Restores the game that ShrinkRay compressed here. README.txt tells more.
{
    unset LD_LIBRARY_PATH LD_PRELOAD LD_AUDIT
    : "${PATH:=/usr/local/bin:/usr/bin:/bin}"
    export PATH

    case "$0" in
        /*) script="$0" ;;
        *) script="$PWD/$0" ;;
    esac

    # Started with a double click, there is nowhere to show anything.
    if [ -z "$SHRINKRAY_WINDOW" ] && [ -n "$DISPLAY$WAYLAND_DISPLAY" ] &&
        [ ! -t 0 ] && [ ! -t 1 ] && [ ! -t 2 ] &&
        command -v konsole >/dev/null 2>&1
    then
        export SHRINKRAY_WINDOW=1
        exec konsole --hold -e bash "$script"
    fi

    if ! command -v python3 >/dev/null 2>&1; then
        echo "This needs the program python3, and it isn't on this computer." >&2
        echo "Install it, then start this again. Nothing was changed." >&2
        exit 1
    fi

    exec /usr/bin/env -i PATH="$PATH" HOME="${HOME:-/}" \\
        python3 -I -S -B -X utf8 -c '
import os, signal, sys

signal.signal(signal.SIGINT, signal.SIG_DFL)
if sys.version_info < (3, 10):
    sys.exit("This needs Python 3.10 or newer. Nothing was changed.")
script = sys.argv[1]
if os.path.islink(script):
    script = os.path.realpath(script)
kit = os.path.dirname(os.path.abspath(script))
if not os.path.isdir(os.path.join(kit, "shrinkray_engine")):
    sys.exit(
        "restore.sh only works inside its own restore-kit folder. "
        "Nothing was changed."
    )
sys.path.append(kit)
try:
    from shrinkray_engine.restore_cli import main
except Exception as error:
    sys.exit(
        f"This restore kit is damaged ({type(error).__name__}). Nothing was "
        "changed. Install ShrinkRay again and restore the game from there."
    )
sys.exit(main(kit))
' "$script"
}
"""

README = """\
{name}
compressed by ShrinkRay


WHAT THIS IS

ShrinkRay compressed this game to save space. The folder above this one,
named {appid}, holds the game's files.

DON'T DELETE, MOVE OR RENAME IT. Without it, the game has to be downloaded
again.

The easiest way to get the game back is ShrinkRay itself. If ShrinkRay or
Decky is gone, the script restore.sh in this folder does the same.


HOW TO RESTORE THE GAME

1. Close the game. If Steam is updating it, wait until that is done.
2. Switch to Desktop Mode: Steam button, Power, Switch to Desktop.
3. Open Konsole, the terminal. It is in the start menu, under System.
4. Type this on one line and press Enter. You can also copy it here, and
   paste it into Konsole with Ctrl+Shift+V:

    bash {script}

The script shows how much free space it needs before it starts. Ctrl+C stops
it safely, and starting it again goes on where it was. At the end, this folder
is gone and the game is back. If Steam updated it while it was compressed, let
Steam verify its files before you play. The script tells how.


IF KONSOLE SAYS "NO SUCH FILE OR DIRECTORY"

The drive has another place now. Find this folder yourself:

1. Open Dolphin, the file manager.
2. Press Ctrl+H. That shows hidden folders, whose names begin with a dot.
3. Go to your Steam library. On a card, that is usually the card itself. On the
   internal drive, it is .local, share, Steam in your home folder.
4. Open these folders: steamapps, .shrinkray, {appid}, restore-kit
5. Press Shift+F4. That opens Konsole in this folder. Then type:

    bash restore.sh

A double click on restore.sh can work too: choose Execute if you are asked. If
it opens as text, use Konsole.
"""


@only_engine_errors()
def install_restore_kit(store: Store, bin_dir: Optional[Path]) -> None:
    """Write the kit into a store, unless the same one is there already.

    The lock must be held and the manifest written. When this returns, the kit
    is on the drive. After an error, nothing of the new one is left.
    """
    kit = store.path / RESTORE_KIT
    files = kit_files(store, store.read_manifest(), bin_dir)
    if _is_same(kit, files, _quoted_script(store)):
        return
    new = store.temporary()
    try:
        folders = {new}
        os.mkdir(new)
        for name, (data, mode) in files.items():
            path = new / name
            if path.parent not in folders:
                os.mkdir(path.parent)
                folders.add(path.parent)
            write_new(path, data, mode)
        for folder in folders:
            fsync_folder(folder)
        if os.path.lexists(kit):
            # A folder can't be replaced in one step. If a kill comes in
            # between, there is no kit until the job is continued.
            os.rename(kit, store.temporary())
        os.rename(new, kit)
    except Exception:
        shutil.rmtree(new, ignore_errors=True)
        raise
    fsync_folder(store.path)
    store.clean()  # the old kit


def kit_size(store: Store, manifest: dict, bin_dir: Optional[Path]) -> int:
    """About how many bytes the kit will take on the drive."""
    return sum(
        -(-len(data) // BLOCK_ON_DRIVE) * BLOCK_ON_DRIVE
        for data, _ in kit_files(store, manifest, bin_dir).values()
    )


def kit_files(store: Store, manifest: dict, bin_dir: Optional[Path]) -> dict:
    """Map the relative path of each file of the kit to its (bytes, mode)."""
    readme = README.format(
        name=printable(manifest["name"]),
        appid=manifest["appid"],
        script=_quoted_script(store),
    )
    files = {
        "restore.sh": (RESTORE_SH.encode(), 0o755),
        "README.txt": (readme.encode("utf-8", "surrogateescape"), 0o644),
    }
    for module in sorted(ENGINE.glob("*.py")):
        if module.name not in NOT_FOR_THE_KIT:
            files[f"{ENGINE.name}/{module.name}"] = (module.read_bytes(), 0o644)
    tool = METHODS[manifest["method"]].tool
    if bin_dir is not None and (Path(bin_dir) / tool).is_file():
        files[f"bin/{tool}"] = ((Path(bin_dir) / tool).read_bytes(), 0o755)
    return files


def write_new(path: Path, data: bytes, mode: int) -> None:
    with open(path, "xb") as out:
        out.write(data)
        out.flush()
        os.fchmod(out.fileno(), mode)
        os.fsync(out.fileno())


def printable(text: str) -> str:
    """Text from outside, without what could confuse a terminal."""
    return "".join(char if char.isprintable() else "?" for char in text)


def quoted(text: str) -> str:
    """The same as shlex.quote, a module that Decky's own Python doesn't have."""
    if re.fullmatch(r"[a-zA-Z0-9_@%+=:,./-]+", text):
        return text
    return "'" + text.replace("'", "'\"'\"'") + "'"


def _quoted_script(store: Store) -> str:
    """The full path of restore.sh, as it has to be typed in a shell."""
    return quoted(os.path.abspath(store.path / RESTORE_KIT / "restore.sh"))


def _is_same(kit: Path, files: dict, script: str) -> bool:
    """Whether a kit has all these files. Others in it do no harm.

    The path in the README does not count. A card may be mounted elsewhere now,
    and a full drive has no room to write the kit again. The README tells what
    to do when its path is out of date.
    """
    if kit.is_symlink():
        return False
    try:
        return all(
            stat.S_IMODE(os.lstat(kit / name).st_mode) == mode
            and _is_same_text((kit / name).read_bytes(), data, script)
            for name, (data, mode) in files.items()
        )
    except OSError:
        return False


def _is_same_text(there: bytes, wanted: bytes, script: str) -> bool:
    """Whether two files are the same, but for another path in place of script."""
    before, path, after = wanted.partition(script.encode("utf-8", "surrogateescape"))
    if not path:
        return there == wanted
    return (
        len(there) > len(before) + len(after)
        and there.startswith(before)
        and there.endswith(after)
    )

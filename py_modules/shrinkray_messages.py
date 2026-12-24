"""What the user reads, in plain and short English.

Each text says what happened, whether anything was lost, and what to do. The
buttons are called Compress, Decompress, Continue (resume), Undo and Delete.

A task is what was being done: "compress", "restore", "estimate" or "delete".
Continuing a compression, or turning back a restore, is "compress" too.
"""

from shrinkray_engine.model import (
    AlreadyPacked,
    AppManifestUnreadable,
    BadInput,
    BadStore,
    Busy,
    ChangeReason,
    Conflict,
    Damaged,
    DepotListUnreadable,
    DriveError,
    EngineError,
    InstallFolderMissing,
    LibraryMissing,
    NoSpace,
    SourceChanged,
    ToolFailed,
    ToolMissing,
    UndoImpossible,
    UnsafePath,
    UnsupportedDrive,
)
from shrinkray_engine.recover import State
from shrinkray_engine.restore_cli import VERIFY, size

FILES_SHOWN = 5

UNEXPECTED = "Something unexpected went wrong; the details are in ShrinkRay's log."

# Requests that make no sense, or come at the wrong moment

BAD_GAME = "ShrinkRay was asked about something that is not a game."
BAD_METHOD = "ShrinkRay doesn't know this compression method."
BAD_MODE = "This is not an update setting that Steam has."
BAD_RUNNING = "ShrinkRay was not told properly which games are running."
MODE_NOT_SAVED = (
    "Your update setting for this game could not be saved, so ShrinkRay should not "
    "change it. Make some room on the Deck's own drive, then try again."
)
STOPPING = "ShrinkRay is being stopped. Nothing new was started."
NOT_WORKING = "ShrinkRay is not working on this game, so there is nothing to cancel."
ALREADY_CANCELLED = "This is already being cancelled. ShrinkRay is turning back."
UNDO_RUNS = "ShrinkRay is turning back already. That can't be cancelled."
JUST_FINISHED = "It is too late to cancel: this has just finished."
ESTIMATE_CANCELLED = "The estimate was cancelled."


def not_installed(name: str) -> str:
    return f"Steam doesn't list {name} as installed. If it is, try again in a moment."


def already_queued(name: str) -> str:
    return f"{name} is already in the queue."


def working_on(name: str) -> str:
    return f"ShrinkRay is working on {name} right now. Wait until it is done."


def running(name: str) -> str:
    return f"{name} is running. Close it first."


def steam_is_busy(name: str) -> str:
    return (
        f"Steam is working on {name}, such as for an update. Wait until Steam is "
        "done, then try again."
    )


def steam_has_plans(name: str) -> str:
    return (
        f"Steam has not finished installing or updating {name}. Let Steam finish, "
        "then compress it."
    )


def shared_folder(name: str, other: str) -> str:
    return (
        f"{name} has the same install folder as {other}, so it can't be compressed "
        f"without breaking {other}."
    )


def already_compressed(name: str) -> str:
    return f"{name} is already compressed."


def not_compressed(name: str) -> str:
    return f"{name} is not compressed."


def nothing_unfinished(name: str) -> str:
    return f"There is nothing to continue or undo for {name}."


def no_archive(name: str) -> str:
    return f"There are no compressed files of {name}."


def keep_archive(name: str) -> str:
    return (
        f"The compressed files of {name} are fine, and they are the only copy of "
        "these game files. So they are not deleted. Decompress the game, or choose "
        "Continue or Undo if it was interrupted."
    )


def unavailable(name: str) -> str:
    return (
        f"The drive with {name} is not there. Its compressed files are on that "
        "drive, so don't format it. Put it back to go on."
    )


def nothing_to_compress(name: str, missing_lists: int) -> str:
    text = f"There is nothing in {name} that can be compressed safely."
    if missing_lists:
        text += (
            " Steam's list of its files is missing or can't be read. Steam makes a "
            "new one when it installs or updates the game."
        )
    return f"{text} Nothing was changed."


# The state of a game


def updated(name: str) -> str:
    return (
        f"Steam updated {name} while it was compressed, so its compressed files are "
        "from an older version. You can choose. Decompress it anyway, and then let "
        "Steam bring it up to date. Or delete the compressed files, and let Steam "
        f"download what is missing. For both, this comes last: {VERIFY}"
    )


def updated_unfinished(name: str) -> str:
    return (
        f"Steam updated {name} in the meantime, so it can't be compressed any "
        "further. Its files that are compressed now are from an older version. "
        "Restore them, or delete them."
    )


def leftover(name: str) -> str:
    return (
        f"{name} was uninstalled in Steam, but its compressed files are still here. "
        "Delete them to free the space."
    )


def interrupted(name: str, unfinished: State) -> str:
    return f"The work on {name} was interrupted. {outcome(name, unfinished)}"


def damaged_notes(name: str) -> str:
    return (
        f"ShrinkRay's notes about {name} are damaged, so its compressed files can't "
        "be used. Delete them, then let Steam download the missing files. "
        f"{VERIFY}"
    )


# How a job ended


def compressed(name: str, saved: int) -> str:
    return f"{name} is compressed. That saved {size(max(saved, 0))}."


def restored(name: str, kept: list, verify: bool) -> str:
    """verify is for a game that Steam may have updated while it was compressed."""
    if kept:
        return (
            f"{name} is decompressed, except for files that were changed meanwhile "
            f"and stay as they are: {some(kept)}. Before you play: {VERIFY}"
        )
    if verify:
        return (
            f"{name} is decompressed. Steam may have updated it while it was "
            f"compressed. So before you play: {VERIFY}"
        )
    return f"{name} is decompressed and ready to play."


def cancelled(name: str, state: State) -> str:
    if state is State.PACKED:
        return f"Cancelled. {name} is still compressed."
    return f"Cancelled. {name} is as it was before."


def too_late(name: str) -> str:
    return f"It was too late to cancel. {name} is decompressed already."


def deleted(name: str, is_installed: bool) -> str:
    text = f"The compressed files of {name} are deleted."
    if is_installed:
        text += f" To let Steam download what is missing: {VERIFY}"
    return text


def steam_began(name: str) -> str:
    return f"Steam began to change {name}, such as for an update, so ShrinkRay stopped."


def changed_during_check(name: str) -> str:
    return (
        f"Steam changed {name} while its files were being checked. Nothing was "
        "compressed. Wait until Steam is done, then try again."
    )


def uninstalled_meanwhile(name: str) -> str:
    return f"{name} was uninstalled in Steam, so ShrinkRay stopped."


def outcome(name: str, state: State) -> str:
    """Where a job that did not finish has left the game."""
    if state is State.PACKING:
        return (
            f"Nothing is lost. A part of {name} is compressed. When you are ready, "
            "choose Continue to compress the rest, or Undo to get it back."
        )
    if state is State.RESTORING:
        return (
            f"Nothing is lost. A part of {name} is still compressed. When you are "
            "ready, choose Continue to decompress the rest."
        )
    if state is State.PACKED:
        return f"Nothing is lost. {name} is still compressed."
    if state is State.NONE:
        return f"Nothing is lost. {name} is not compressed."
    return ""


# Errors


def explain(error: EngineError, name: str, task: str) -> str:
    """What an error of the engine means for the user. See ERRORS."""
    for kind in type(error).__mro__:
        if kind in ERRORS:
            return ERRORS[kind](error, name, task)
    return UNEXPECTED


def tells_all(error: EngineError) -> bool:
    """Whether the text of an error needs no outcome() after it."""
    return isinstance(
        error, (Damaged, BadStore, Conflict, UndoImpossible, LibraryMissing, Busy)
    )


def _bad_input(error, name, task):
    return f"{name} can't be worked on like this. Nothing was changed."


def _library_missing(error, name, task):
    return (
        f"The drive with {name} is not there. Put it back, then try again. Don't "
        "format it: the game's files are on it."
    )


def _install_folder_missing(error, name, task):
    return f"The folder of {name} is gone. Let Steam bring it back. {VERIFY}"


def _unsupported_drive(error, name, task):
    return (
        f"{name} is on a drive formatted as exFAT, NTFS or FAT. Such a drive doesn't "
        "record exactly when a file was changed, so games on it can't be compressed "
        "safely. Move the game to another drive in Steam first."
    )


def _app_manifest_unreadable(error, name, task):
    return (
        f"Steam's notes about {name} can't be read right now. Steam may be writing "
        "them. Try again in a moment."
    )


def _depot_list_unreadable(error, name, task):
    return (
        f"Steam's list of the files of {name} can't be read, so ShrinkRay can't tell "
        "which files are safe to compress."
    )


def _tool_missing(error, name, task):
    return (
        "A compression program that ShrinkRay needs (lz4, zstd or xz) is missing or "
        "can't be started. Reinstall ShrinkRay, then try again."
    )


def _tool_failed(error, name, task):
    if error.killed:
        return (
            "A compression program was ended by the system, perhaps because memory "
            "ran out. Restart the Deck, then try again."
        )
    return "A compression program stopped with an error. Try again."


def _source_changed(error, name, task):
    path = error.path
    if error.reason is ChangeReason.MISSING:
        what = f"A file of {name} disappeared meanwhile: {path}."
    elif error.reason is ChangeReason.CAME_BACK:
        what = f"A file of {name} that was compressed is there again: {path}."
    elif error.reason is ChangeReason.CONTENT:
        what = f"A file of {name} is not the one that was compressed: {path}."
    else:
        what = f"A file of {name} changed meanwhile: {path}."
    return f"{what} It was left as it is. Wait until Steam is done with the game."


def _no_space(error, name, task):
    text = "There is not enough free space on the drive."
    if error.needed is not None and error.free is not None:
        needed, free = size(error.needed, up=True), size(error.free)
        text += f" It needs {needed}, and {free} is free."
    return f"{text} Move or delete something else on it, then try again."


def _drive_error(error, name, task):
    reason = getattr(error.__cause__, "strerror", None)
    said = f" ({reason})" if reason else ""
    return (
        f"The drive with {name} refused to read or write something{said}. Check that "
        "it is in place and not write-protected, then try again."
    )


def _already_packed(error, name, task):
    return f"{name} already has compressed files. Nothing was changed."


def _conflict(error, name, task):
    return (
        f"Other files are where files of {name} belong: {some(error.paths)}. Nothing "
        "was overwritten, and both copies are still there. To keep the files that "
        "are there now, delete the compressed ones, and then let Steam check the "
        "game. To get the compressed ones back, move the others out of the game's "
        f"folder and decompress it again. For both, this comes last: {VERIFY}"
    )


def _undo_impossible(error, name, task):
    return (
        f"{name} can't be compressed again, because some of its files were changed "
        f"meanwhile: {some(error.paths)}. Nothing is lost. Choose Continue to "
        "decompress the rest."
    )


def _damaged(error, name, task):
    count = len(error.chunks)
    parts = "One compressed part" if count == 1 else f"{count} compressed parts"
    text = f"{parts} of {name} can't be read."
    if error.files:
        text += f" These files could not be brought back: {some(error.files)}."
    if task == "restore":
        text += " All the others were."
        button = "Continue"
    else:
        text += " Nothing was deleted because of it."
        button = "Undo"
    if count == 1:
        return (
            f"{text} It may be a passing fault, so try {button} again. If this comes "
            f"back, let Steam download the missing files. {VERIFY} Then choose "
            f"{button} to finish."
        )
    return (
        f"{text} Let Steam download the missing files. {VERIFY} Then choose {button} "
        "to finish, or delete the compressed files."
    )


def _busy(error, name, task):
    return (
        f"Something else is already working on {name}, such as its restore script. "
        "Wait until that is done, then try again."
    )


def _bad_store(error, name, task):
    return damaged_notes(name)


def _unsafe_path(error, name, task):
    where = f": {error.path}" if error.path else ""
    return (
        f"A folder of {name} was replaced by a link or a file{where}. ShrinkRay "
        "doesn't follow links. Put the real folder back, then try again."
    )


ERRORS = {
    BadInput: _bad_input,
    LibraryMissing: _library_missing,
    InstallFolderMissing: _install_folder_missing,
    UnsupportedDrive: _unsupported_drive,
    AppManifestUnreadable: _app_manifest_unreadable,
    DepotListUnreadable: _depot_list_unreadable,
    ToolMissing: _tool_missing,
    ToolFailed: _tool_failed,
    SourceChanged: _source_changed,
    NoSpace: _no_space,
    DriveError: _drive_error,
    AlreadyPacked: _already_packed,
    Conflict: _conflict,
    UndoImpossible: _undo_impossible,
    Damaged: _damaged,
    Busy: _busy,
    BadStore: _bad_store,
    UnsafePath: _unsafe_path,
}


def some(paths: list) -> str:
    text = ", ".join(paths[:FILES_SHOWN])
    more = len(paths) - FILES_SHOWN
    return f"{text} and {more} more" if more > 0 else text

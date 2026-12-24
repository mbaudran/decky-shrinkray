"""Recovery: what an interrupted job left behind, and how to go on.

Both jobs are loops that can be run again at any moment, so there is little to
do here but choose one. The journal's latest "started" tells which way a game
was going:

    state       resume           undo
    PACKING     continue_pack    unpack
    RESTORING   unpack           continue_pack
    PACKED      nothing          unpack
    NONE        clean leftovers  clean leftovers

An undo is a job like any other. It journals its own "started" before it
changes a file or a chunk, so if it is interrupted, resume goes on with the
undo. Until then, while it only looks, the old direction stands.

A restore that was killed after its "done" is still RESTORING, because its
store is there and would block a new compression. All files were back then, so
resume only tells which ones were kept and removes the store, whatever became of
the game since.

discard_archive is the way out when neither works.
"""

import os
import time
from contextlib import suppress
from enum import Enum
from pathlib import Path
from typing import Optional

from .control import OnKept, Progress, ShouldStop
from .model import BadStore, Game, LibraryMissing, UndoImpossible, UnsafePath
from .pack import continue_locked_pack
from .paths import (
    clean_all_parts,
    install_folder,
    is_original,
    resolve_inside,
)
from .store import (
    JOURNAL,
    MANIFEST,
    RESTORE_KIT,
    TEMPORARY_NAME,
    Store,
    delete_trash,
    only_engine_errors,
    store_dir,
)
from .unpack import unpack_locked

# How often to look at a store that seems damaged, as another worker may have
# been writing to it at that moment.
LOOKS = 3
LOOK_DELAY = 0.05  # seconds in between


class State(Enum):
    NONE = "none"  # not compressed
    PACKING = "packing"  # a compression, or the undo of a restore, is unfinished
    PACKED = "packed"
    RESTORING = "restoring"  # a restore, or the undo of a compression, is unfinished
    UNAVAILABLE = "unavailable"  # the library is not there


@only_engine_errors()
def inspect(game_dir: Path) -> State:
    """The state of a game, given its store folder, as store_dir gives it.

    Changes nothing, and needs no lock: while a job runs, this is the state it
    would leave if it was killed now. Raises BadStore if the store is damaged.
    """
    store = Store(game_dir)
    for look in range(1, LOOKS + 1):
        try:
            state = _look(store)
        except (BadStore, OSError):
            if not store.has_library():
                return State.UNAVAILABLE
            if look == LOOKS:
                raise
            time.sleep(LOOK_DELAY)
            continue
        # Last, because a card can be taken out while this reads.
        return state if store.has_library() else State.UNAVAILABLE


@only_engine_errors()
def resume(
    game: Game,
    bin_dir: Optional[Path],
    progress: Progress,
    should_stop: ShouldStop,
    on_kept: Optional[OnKept] = None,
) -> bool:
    """Finish whatever was interrupted, in the direction it was going.

    Returns False if should_stop ended it early, and True if there is nothing
    left to do. on_kept is for unpack.
    """
    store = Store(store_dir(game))
    if _was_never_used(store):
        return True
    with store.lock():
        state = _locked_state(store)
        if state is State.PACKING:
            result = continue_locked_pack(store, game, bin_dir, progress, should_stop)
            return result.completed
        if state is State.RESTORING:
            return restore_locked(
                store, game, bin_dir, progress, should_stop, on_kept
            )
        if state is State.NONE:
            _clean(store)
        return True


def restore_locked(
    store: Store,
    game: Game,
    bin_dir: Optional[Path],
    progress: Progress,
    should_stop: ShouldStop,
    on_kept: Optional[OnKept] = None,
) -> bool:
    """Give a game its files back, whatever state its store is in.

    For a caller that already holds the store's lock. Unlike undo and resume,
    this never compresses. Returns like resume.
    """
    if _only_store_is_left(store):
        if on_kept is not None:
            for path in _kept_paths(store):
                on_kept(path)
        store.remove()
        return True
    return unpack_locked(store, game, bin_dir, progress, should_stop, on_kept)


@only_engine_errors()
def undo(
    game: Game,
    bin_dir: Optional[Path],
    progress: Progress,
    should_stop: ShouldStop,
    on_kept: Optional[OnKept] = None,
) -> bool:
    """Turn back: a compression to normal, a restore to compressed.

    A finished compression is restored. Returns like resume. Raises
    UndoImpossible for a restore that kept files; resume can finish it.
    """
    store = Store(store_dir(game))
    if _was_never_used(store):
        return True
    with store.lock():
        state = _locked_state(store)
        if state in (State.PACKING, State.PACKED):
            return unpack_locked(
                store, game, bin_dir, progress, should_stop, on_kept
            )
        if state is State.RESTORING:
            kept = _kept_files(store, game)
            if kept:
                raise UndoImpossible(kept)
            result = continue_locked_pack(store, game, bin_dir, progress, should_stop)
            return result.completed
        _clean(store)
        return True


@only_engine_errors()
def discard_archive(game: Game) -> None:
    """Delete a game's compressed files, whatever state they are in.

    WARNING: this can destroy the only copy of the game's data. Files that were
    compressed and not yet restored are gone after it, and only a download can
    bring them back. The engine never calls this. It is for a user who asked
    for it and confirmed it, such as when an archive is damaged, or when a
    Conflict is settled in favour of the files that are there.

    The game's own files stay as they are. Only unfinished files of a restore
    are removed. A damaged archive is not read, so it is no obstacle.
    """
    store = Store(store_dir(game))
    if _was_never_used(store):
        return
    with store.lock():
        # A symlink in place of the game's folder: no restore wrote behind it.
        with suppress(UnsafePath):
            clean_all_parts(install_folder(game, may_be_missing=True))
        store.clean()
        if os.path.lexists(store.path):
            store.remove()


@only_engine_errors()
def clean_trash(library: Path) -> None:
    """Delete what interrupted removals left in a library, for use at startup.

    It never touches a store, and can run beside any job.
    """
    steamapps = Path(library) / "steamapps"
    if not steamapps.is_dir():
        raise LibraryMissing(f"the Steam library {library} is not available")
    delete_trash(steamapps / ".shrinkray")


def _look(store: Store) -> State:
    # The journal comes before the manifest. If a restore ends in between, the
    # manifest is gone. The other way round, only the journal would be, and
    # this would look like a compression that has just begun.
    events = store.events()
    store.verified()  # raises BadStore for an event that can't be relied on
    try:
        names = os.listdir(store.path)
    except FileNotFoundError:
        return State.NONE
    # The restore kit says nothing about the game.
    names = {name for name in names if not TEMPORARY_NAME.fullmatch(name)}
    names.discard(RESTORE_KIT)
    if not names:
        return State.NONE
    try:
        store.read_manifest()
    except UnsafePath as error:
        raise BadStore(f"the manifest is damaged: {error}") from error
    last = _last_job_event(events)
    if last is None:
        # Killed before it could journal "started". Nothing comes before that.
        if events or names - {MANIFEST, JOURNAL}:
            raise BadStore("the journal does not tell how its chunks were made")
        return State.PACKING
    if last["job"] == "unpack":
        return State.RESTORING  # also when done: its store is still there
    return State.PACKING if last["event"] == "started" else State.PACKED


def _last_job_event(events: list) -> Optional[dict]:
    last = None
    for event in events:
        if event["event"] in ("started", "done"):
            if event.get("job") not in ("pack", "unpack"):
                raise BadStore(f"the journal has a damaged {event['event']} event")
            last = event
    return last


def _locked_state(store: Store) -> State:
    """The state, which nobody else can change while the lock is held."""
    state = inspect(store.path)
    if state is State.UNAVAILABLE:
        raise LibraryMissing("the Steam library is gone")
    return state


def _was_never_used(store: Store) -> bool:
    """Whether the library has no stores at all, so that not even a lock is made."""
    return store.has_library() and not store.path.parent.exists()


def _clean(store: Store) -> None:
    """Remove what a killed job left that holds no game data."""
    store.clean()
    with suppress(FileNotFoundError):
        if RESTORE_KIT in os.listdir(store.path):
            store.remove()
        else:
            os.rmdir(store.path)


def _only_store_is_left(store: Store) -> bool:
    """Whether a restore was done, and nothing has begun since.

    It dropped every chunk before that. If one is trusted all the same, the
    journal is odd, and the restore has to look at everything again.
    """
    last = _last_job_event(store.events())
    return last == {"event": "done", "job": "unpack"} and not store.verified()


def _kept_paths(store: Store) -> list:
    """The files that restores have kept since the latest compression began.

    A compression only starts if every file is the original or in good chunks.
    So what was kept before the latest one no longer matters.
    """
    kept = {}  # each path once, in order
    for event in store.events():
        if event == {"event": "started", "job": "pack"}:
            kept = {}
        elif event["event"] == "kept":
            kept[event.get("path")] = None
    return list(kept)


def _kept_files(store: Store, game: Game) -> list:
    """The kept files that a compression would refuse.

    A file that is not there is left to the compression, which knows what is
    missing.
    """
    kept = _kept_paths(store)
    folder = install_folder(game, may_be_missing=True)
    return [
        file["path"]
        for file in store.read_manifest()["files"]
        if file["path"] in kept and _is_another(folder, file)
    ]


def _is_another(folder: Path, file: dict) -> bool:
    try:
        info = os.lstat(resolve_inside(folder, file["path"]))
    except FileNotFoundError:
        return False
    except UnsafePath:
        return True
    return not is_original(info, file)

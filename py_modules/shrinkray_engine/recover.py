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
resume only removes the store, whatever became of the game since.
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
from .paths import install_folder, is_original, resolve_inside
from .store import (
    JOURNAL,
    MANIFEST,
    TEMPORARY_NAME,
    Store,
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
            if _only_store_is_left(store):
                store.remove()
                return True
            return unpack_locked(
                store, game, bin_dir, progress, should_stop, on_kept
            )
        if state is State.NONE:
            _clean(store)
        return True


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
    names = {name for name in names if not TEMPORARY_NAME.fullmatch(name)}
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
        os.rmdir(store.path)


def _only_store_is_left(store: Store) -> bool:
    """Whether a restore was done, and nothing has begun since.

    It dropped every chunk before that. If one is trusted all the same, the
    journal is odd, and the restore has to look at everything again.
    """
    last = _last_job_event(store.events())
    return last == {"event": "done", "job": "unpack"} and not store.verified()


def _kept_files(store: Store, game: Game) -> list:
    """The files that this restore kept and a compression would refuse.

    A compression only starts if every file is the original or in good chunks.
    So what was kept before the latest one no longer matters. A file that is
    not there is left to the compression, which knows what is missing.
    """
    kept = []
    for event in store.events():
        if event == {"event": "started", "job": "pack"}:
            kept = []
        elif event["event"] == "kept":
            kept.append(event.get("path"))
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

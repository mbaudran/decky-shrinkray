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
"""

import os
from contextlib import suppress
from enum import Enum
from pathlib import Path
from typing import Optional

from .model import BadStore, Game, LibraryMissing, UndoImpossible, UnsafePath
from .pack import Progress, ShouldStop, continue_pack
from .paths import install_folder, is_original, resolve_inside
from .store import TEMPORARY_NAME, Store, store_dir
from .unpack import OnKept, unpack

# How often to look at a store that seems damaged, as another worker may have
# been writing to it at that moment.
LOOKS = 3


class State(Enum):
    NONE = "none"  # not compressed
    PACKING = "packing"  # a compression, or the undo of a restore, is unfinished
    PACKED = "packed"
    RESTORING = "restoring"  # a restore, or the undo of a compression, is unfinished
    UNAVAILABLE = "unavailable"  # the library is not there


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
            continue
        # Last, because a card can be taken out while this reads.
        return state if store.has_library() else State.UNAVAILABLE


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
    state = _state_of(game)
    if state is State.PACKED:
        return True
    if state is State.PACKING:
        return continue_pack(game, bin_dir, progress, should_stop).completed
    if state is State.RESTORING:
        return unpack(game, bin_dir, progress, should_stop, on_kept)
    return _clean(game)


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
    state = _state_of(game)
    if state in (State.PACKING, State.PACKED):
        return unpack(game, bin_dir, progress, should_stop, on_kept)
    if state is State.RESTORING:
        kept = _kept_files(game)
        if kept:
            raise UndoImpossible(kept)
        return continue_pack(game, bin_dir, progress, should_stop).completed
    return _clean(game)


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
    if all(TEMPORARY_NAME.fullmatch(name) for name in names):
        return State.NONE
    store.read_manifest()
    state = State.PACKING  # killed before it could journal "started"
    for event in events:
        if event["event"] not in ("started", "done"):
            continue
        if event.get("job") not in ("pack", "unpack"):
            raise BadStore(f"the journal has a damaged {event['event']} event")
        if event["job"] == "unpack":
            state = State.RESTORING  # also when done: its store is still there
        elif event["event"] == "started":
            state = State.PACKING
        else:
            state = State.PACKED
    return state


def _state_of(game: Game) -> State:
    state = inspect(store_dir(game))
    if state is State.UNAVAILABLE:
        raise LibraryMissing(f"the Steam library {game.library} is not available")
    return state


def _clean(game: Game) -> bool:
    """Remove what a killed job left that holds no game data."""
    store = Store(store_dir(game))
    if not store.path.parent.exists():
        return True
    with store.lock():
        store.clean()
        with suppress(OSError):  # only an empty folder can be removed like this
            os.rmdir(store.path)
        # If it is still there, another job began just before the lock.
        return not store.path.exists()


def _kept_files(game: Game) -> list:
    """The files a restore kept that still are not the originals."""
    store = Store(store_dir(game))
    kept = {e.get("path") for e in store.events() if e["event"] == "kept"}
    folder = install_folder(game, may_be_missing=True)
    return [
        file["path"]
        for file in store.read_manifest()["files"]
        if file["path"] in kept and not _is_back(folder, file)
    ]


def _is_back(folder: Path, file: dict) -> bool:
    try:
        return is_original(os.lstat(resolve_inside(folder, file["path"])), file)
    except (FileNotFoundError, UnsafePath):
        return False

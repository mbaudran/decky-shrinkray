"""How much free space a restore needs, and what it can restore at all.

There are two rules. The journal tells which one holds, so a restore that is
continued keeps the one it began with:

- After a finished compression, a margin has to stay free. The drive is the
  user's again, and other programs need room too.
- A compression that never finished is turned back with what there is. It began
  without that margin, so asking for it could make a cancel impossible. Its
  chunks are given back from the last one to the first, which mirrors how they
  were made. So the room that was enough to get there is enough to go back.
"""

import math
import os
from contextlib import suppress

from .manifest import chunk_pieces
from .methods import METHODS
from .model import Game
from .pack import CHUNK_SIZE, plan
from .paths import resolve_inside
from .store import Store, only_engine_errors

FREE_SPACE_MARGIN = 1 << 30


@only_engine_errors()
def space_needed(store: Store) -> int:
    """The free bytes a restore of this store needs, given what is left to do.

    After a finished compression, that is what the missing files will take
    beyond their chunks, room for the largest file and its chunks to exist side
    by side, and a margin. To turn back one that never finished, it is exactly
    what will be in use at the fullest moment. Files that can't be restored
    don't count. It is 0 if there is nothing to write.
    """
    manifest = store.read_manifest()
    folder = store.path.parent.parent / "common" / manifest["install_dir"]
    verified = store.verified()
    missing = []
    for file in manifest["files"]:
        try:
            os.lstat(resolve_inside(folder, file["path"]))
        except FileNotFoundError:
            missing.append(file)
    bad = bad_chunks(store, chunk_pieces(manifest), verified)
    to_restore, lost = sort_out(missing, bad)
    if turns_back_a_pack(store.events()):
        return space_to_turn_back(store, manifest, to_restore, lost)
    return space_for(manifest, to_restore, lost, verified)


def expected_space(game: Game, files: list, ratio: float) -> int:
    """What space_needed will tell once these files are compressed.

    ratio is the compressed size divided by the original, as estimated.
    """
    if not files:
        return 0
    manifest = plan(game, "", files, METHODS["balanced"], CHUNK_SIZE)
    verified = {
        chunk: {"compressed_size": math.ceil(ratio * sum(p.length for p in pieces))}
        for chunk, pieces in chunk_pieces(manifest).items()
    }
    return space_for(manifest, manifest["files"], [], verified)


def turns_back_a_pack(events: list) -> bool:
    """Whether the latest compression never finished."""
    finished = False
    for event in events:
        if event.get("job") == "pack":
            finished = event["event"] == "done"
    return not finished


def turning_back_order(chunks: dict, missing: set) -> list:
    """The order in which to give back the chunks of an unfinished compression.

    First those that only have to be deleted, because that makes room.
    """

    def has_missing(chunk: str) -> bool:
        return any(piece.file["path"] in missing for piece in chunks[chunk])

    return sorted(reversed(chunks), key=has_missing)


def space_to_turn_back(
    store: Store, manifest: dict, to_restore: list, lost: list
) -> int:
    """How much more will be in use at the fullest moment than there is now."""
    left = {file["path"]: file["size"] for file in to_restore}
    gone = {file["path"] for file in lost}
    chunks = chunk_pieces(manifest)
    used = fullest = 0
    waiting = []
    for chunk in turning_back_order(chunks, {*left, *gone}):
        for piece in chunks[chunk]:
            if piece.file["path"] in left:
                left[piece.file["path"]] -= piece.length
                used += piece.length
        fullest = max(fullest, used)
        waiting.append(chunk)
        for other in list(waiting):
            paths = {piece.file["path"] for piece in chunks[other]}
            if not paths & gone and not any(left.get(path) for path in paths):
                waiting.remove(other)
                with suppress(FileNotFoundError):
                    used -= os.lstat(store.chunk_path(other)).st_size
    return fullest


def bad_chunks(store: Store, chunks: dict, verified: dict) -> set:
    """The chunks that can be seen not to give anything back."""
    return {
        chunk
        for chunk, pieces in chunks.items()
        if not store.is_good(chunk, verified)
        or len(verified[chunk]["piece_hashes"]) != len(pieces)
    }


def sort_out(missing: list, bad: set) -> tuple:
    """Split missing files into those to restore and those in bad chunks."""
    to_restore, lost = [], []
    for file in missing:
        is_lost = any(piece["chunk"] in bad for piece in file["pieces"])
        (lost if is_lost else to_restore).append(file)
    return to_restore, lost


def space_for(manifest: dict, to_restore: list, lost: list, verified: dict) -> int:
    """The free bytes to restore a finished compression, with the margin."""
    if not to_restore:
        return 0
    wanted = {file["path"] for file in to_restore}
    stays = {piece["chunk"] for file in lost for piece in file["pieces"]}
    grown = 0
    for chunk, pieces in chunk_pieces(manifest).items():
        all_bytes = sum(piece.length for piece in pieces)
        to_write = sum(p.length for p in pieces if p.file["path"] in wanted)
        if to_write == 0:
            continue
        growth = to_write
        if chunk not in stays:
            growth -= verified[chunk]["compressed_size"]
        if to_write < all_bytes:
            # It may free more than it gives back, but perhaps only at the end.
            growth = max(growth, 0)
        grown += growth
    largest = max(
        sum(
            verified[chunk]["compressed_size"]
            for chunk in {piece["chunk"] for piece in file["pieces"]}
        )
        for file in to_restore
    )
    return grown + max(CHUNK_SIZE, largest) + FREE_SPACE_MARGIN

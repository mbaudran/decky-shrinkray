"""How much free space a restore needs, and what it can restore at all."""

import os

from .manifest import chunk_pieces
from .pack import CHUNK_SIZE
from .paths import resolve_inside
from .store import Store

FREE_SPACE_MARGIN = 1 << 30


def space_needed(store: Store) -> int:
    """The free bytes a restore of this store needs, given what is left to do.

    That is what the missing files will take beyond their chunks, room for the
    largest file and its chunks to exist side by side, and a margin. Files that
    can't be restored don't count. It is 0 if there is nothing to write.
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
    return space_for(manifest, *sort_out(missing, bad), verified)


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

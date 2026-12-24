"""What a manifest says: which files were compressed, and where each byte is.

A piece's offset is its place in the chunk. Its hash is not known yet when the
manifest is written, so it is recorded in the chunk's verified event.

The id is random and never changes. A card can be mounted anywhere, and a game can
have an archive on more than one, so only the id tells which archive this is.
"""

import re
import secrets
from typing import NamedTuple

from .methods import METHODS
from .model import BadStore, NewerStore, UnsafePath
from .paths import check_relative, is_plain_name

VERSION = 1
ARCHIVE_ID = re.compile(r"[0-9a-f]{32}")
CHUNK_NAME = re.compile(r"[0-9]+\.(lz4|zst|xz)")


class Piece(NamedTuple):
    file: dict  # the file's record in the manifest
    file_offset: int  # where the piece starts in that file
    length: int


def new_archive_id() -> str:
    return secrets.token_hex(16)


def is_archive_id(value) -> bool:
    return isinstance(value, str) and ARCHIVE_ID.fullmatch(value) is not None


def chunk_pieces(manifest: dict) -> dict:
    """Map each chunk to its pieces, in the order they are stored in it."""
    chunks = {}
    for file in manifest["files"]:
        file_offset = 0
        for piece in file["pieces"]:
            pieces = chunks.setdefault(piece["chunk"], [])
            pieces.append((piece["offset"], Piece(file, file_offset, piece["length"])))
            file_offset += piece["length"]
    return {
        chunk: [piece for _, piece in sorted(pieces, key=lambda item: item[0])]
        for chunk, pieces in chunks.items()
    }


def file_places(chunks: dict) -> dict:
    """Map each file's path to its [(chunk, number of the piece in it, piece)]."""
    places = {}
    for chunk, pieces in chunks.items():
        for number, piece in enumerate(pieces):
            places.setdefault(piece.file["path"], []).append((chunk, number, piece))
    return places


def check_manifest(manifest: dict) -> None:
    """Raise unless every field is sound and every byte of every file has a place."""
    try:
        version = manifest["version"]
        if version != VERSION:
            kind = NewerStore if is_count(version) and version > VERSION else BadStore
            raise kind(f"unknown manifest version {version!r}")
        if not is_plain_name(manifest["install_dir"]):
            raise UnsafePath(f"bad install folder {manifest['install_dir']!r}")
        sound = (
            is_archive_id(manifest["id"])
            and type(manifest["appid"]) is int
            and isinstance(manifest["name"], str)
            and manifest["method"] in METHODS
            and len(manifest["files"]) > 0
        )
        paths = set()
        used = {}
        for file in manifest["files"]:
            check_relative(file["path"])
            paths.add(file["path"])
            sound = (
                sound
                and is_count(file["mode"])
                and type(file["mtime_ns"]) is int
                and is_count(file["size"])
                and file["size"] == sum(p["length"] for p in file["pieces"]) > 0
            )
            for piece in file["pieces"]:
                sound = (
                    sound
                    and CHUNK_NAME.fullmatch(piece["chunk"]) is not None
                    and is_count(piece["offset"])
                    and is_count(piece["length"])
                    and piece["length"] > 0
                )
                used.setdefault(piece["chunk"], []).append(
                    (piece["offset"], piece["length"])
                )
        sound = sound and len(paths) == len(manifest["files"])
        for places in used.values():
            end = 0
            for offset, length in sorted(places):
                sound = sound and offset == end
                end = offset + length
    except (KeyError, TypeError, AttributeError) as error:
        raise BadStore(f"the manifest is damaged: {error!r}") from error
    if not sound:
        raise BadStore("the manifest is damaged")


def is_count(value) -> bool:
    return type(value) is int and value >= 0

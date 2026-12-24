"""Steam's list of the files in a depot, one of the parts a game is made of.

    <Steam>/depotcache/<depot id>_<manifest id>.manifest

It is a row of blocks. Each has a magic number, its length and that many bytes;
the last one is only a magic number. Two of them matter here, both protobuf:

    payload     1  a file, repeated:
                       1  path, with backslashes
                       2  size
                       3  flags
                       4  SHA-1 of the path in lower case
                       5  SHA-1 of the content
                       6  its chunks, repeated
    metadata    1  depot id
                2  manifest id
                4  whether the paths are encrypted

Nothing in it is taken for granted. Whatever is wrong with it, all of the list
is refused: a part of one could lack the mark that a file is the user's.
"""

import os
import re
import struct
from pathlib import Path
from typing import Iterator, NamedTuple

from .model import DepotListUnreadable, UnsafePath
from .paths import check_relative

USER_SETTINGS = 1 | 2
FOLDER = 64
SYMLINK = 512

LARGEST = 64 << 20  # a game of 100 GB has a list of some 10 MB
MOST_FILES = 1_000_000  # within that size, tiny records could be 13 million
LIST_NAME = re.compile(r"([0-9]{1,10})_([0-9]{1,20})\.manifest")

PAYLOAD = 0x71F617D0
METADATA = 0x1F4812BE
SIGNATURE = 0x1B81B817
END = 0x32C415AB

NUMBER, FIXED64, BYTES, FIXED32 = 0, 1, 2, 5  # protobuf's wire types
PAYLOAD_FIELDS = {1: BYTES}
FILE_FIELDS = {1: BYTES, 2: NUMBER, 3: NUMBER, 4: BYTES, 5: BYTES, 6: BYTES}
METADATA_FIELDS = {1: NUMBER, 2: NUMBER, 4: NUMBER}

SHA1_LENGTH = 20


class DepotFile(NamedTuple):
    path: str  # relative to the game's folder, with slashes
    size: int
    sha1: str  # of the content, in hex; "" if there is none
    flags: int


class _Damaged(ValueError):
    pass


def read_depot_list(path: Path) -> list[DepotFile]:
    """Everything in a depot, folders and links too.

    Raises DepotListUnreadable, also when the list is of another depot or
    manifest than the file's name says.
    """
    path = Path(path)
    name = LIST_NAME.fullmatch(path.name)
    try:
        if name is None:
            raise _Damaged("its name is not that of a list")
        with open(path, "rb") as file:
            data = file.read(LARGEST + 1)
        if len(data) > LARGEST:
            raise _Damaged("it is too large")
        blocks = _blocks(data)
        if PAYLOAD not in blocks or METADATA not in blocks:
            raise _Damaged("a part is missing")
        metadata = dict(_fields(data, *blocks[METADATA], METADATA_FIELDS))
        if (metadata.get(1), metadata.get(2)) != (int(name[1]), int(name[2])):
            raise _Damaged("it is the list of something else")
        if metadata.get(4):
            raise _Damaged("its paths are encrypted")
        files = []
        for _, (start, end) in _fields(data, *blocks[PAYLOAD], PAYLOAD_FIELDS):
            if len(files) == MOST_FILES:
                raise _Damaged("it has too many files")
            files.append(_file(data, start, end))
        return files
    except (OSError, _Damaged, UnsafePath) as error:
        raise DepotListUnreadable(f"can't use Steam's list {path}: {error}") from error


def _blocks(data: bytes) -> dict:
    """Map the magic number of each block to where its bytes (start, end)."""
    blocks = {}
    at = 0
    while True:
        try:
            (magic,) = struct.unpack_from("<I", data, at)
            if magic == END:
                break
            (length,) = struct.unpack_from("<I", data, at + 4)
        except struct.error:
            raise _Damaged("it is cut off") from None
        start = at + 8
        at = start + length
        if magic not in (PAYLOAD, METADATA, SIGNATURE) or magic in blocks:
            raise _Damaged(f"it has an unexpected part {magic:#x}")
        if at > len(data):
            raise _Damaged("it is cut off")
        blocks[magic] = (start, at)
    if at + 4 != len(data):
        raise _Damaged("something follows its end")
    return blocks


def _file(data: bytes, start: int, end: int) -> DepotFile:
    fields = dict(_fields(data, start, end, FILE_FIELDS))
    if 1 not in fields:
        raise _Damaged("a file has no path")
    first, last = fields[1]
    path = os.fsdecode(data[first:last]).replace("\\", "/")
    check_relative(path)
    size = fields.get(2, 0)
    if size >= 1 << 63:
        raise _Damaged(f"{path!r} is impossibly large")
    hashes = [data[slice(*fields.get(number, (0, 0)))] for number in (4, 5)]
    if any(len(each) not in (0, SHA1_LENGTH) for each in hashes):
        raise _Damaged(f"{path!r} has a hash of the wrong length")
    return DepotFile(path, size, hashes[1].hex(), fields.get(3, 0))


def _fields(data: bytes, at: int, end: int, wanted: dict) -> Iterator[tuple]:
    """Yield (number, value) of the wanted fields of a protobuf message.

    wanted maps their numbers to the type they must have. The value of BYTES is
    its (start, end) in data. Any other field is only checked for its length.
    """
    while at < end:
        tag, at = _number(data, at, end)
        number, kind = tag >> 3, tag & 7
        if kind == NUMBER:
            value, at = _number(data, at, end)
        elif kind == BYTES:
            length, at = _number(data, at, end)
            value = (at, at + length)
            at += length
        elif kind in (FIXED32, FIXED64):
            value = None
            at += 4 if kind == FIXED32 else 8
        else:
            raise _Damaged("a field has an unknown type")
        if at > end:
            raise _Damaged("a field is longer than what holds it")
        if not number or wanted.get(number, kind) != kind:
            raise _Damaged(f"field {number} has the wrong type")
        if number in wanted:
            yield number, value


def _number(data: bytes, at: int, end: int) -> tuple:
    """(a varint of up to 64 bits, where it ends)."""
    value = shift = 0
    while at < end and shift < 64:
        byte = data[at]
        at += 1
        value |= (byte & 127) << shift
        if byte < 128:
            if value >= 1 << 64:
                break
            return value, at
        shift += 7
    raise _Damaged("a number is cut off or too large")

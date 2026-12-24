"""Steam's list of a depot's files, which may be damaged in any way."""

import hashlib
import os
import random
import struct

import pytest
from fake_steam import (
    END,
    FOLDER,
    METADATA,
    PAYLOAD,
    SIGNATURE,
    SYMLINK,
    USER_SETTINGS,
    block,
    depot_list,
    field,
    listed,
    metadata,
    payload,
    varint,
)

from shrinkray_engine import depot as depot_module
from shrinkray_engine.depot import DepotFile, read_depot_list
from shrinkray_engine.model import DepotListUnreadable, EngineError

DEPOT, MANIFEST = 481, 6_000_000_000_000_000_001
ENDING = struct.pack("<I", END)
SIZE = 1 << 20
NO_SHA1 = "0" * 40


@pytest.fixture
def read(tmp_path):
    def read_bytes(data, name=f"{DEPOT}_{MANIFEST}.manifest"):
        path = tmp_path / name
        path.write_bytes(data)
        return read_depot_list(path)

    return read_bytes


def sample():
    records = [
        listed("data", flags=FOLDER, sha1=bytes(20)),
        listed("data/a.pak", b"some content"),
        listed("settings.ini", b"volume", flags=USER_SETTINGS),
        listed("link", flags=SYMLINK, sha1=bytes(20)),
        listed("empty"),
    ]
    return depot_list(records, DEPOT, MANIFEST)


def in_payload(data):
    return block(PAYLOAD, data) + metadata(DEPOT, MANIFEST) + ENDING


def test_reads_every_field(read):
    assert read(sample()) == [
        DepotFile("data", 0, NO_SHA1, FOLDER),
        DepotFile("data/a.pak", 12, hashlib.sha1(b"some content").hexdigest(), 0),
        DepotFile("settings.ini", 6, hashlib.sha1(b"volume").hexdigest(), 1),
        DepotFile("link", 0, NO_SHA1, SYMLINK),
        DepotFile("empty", 0, hashlib.sha1().hexdigest(), 0),
    ]


def test_large_numbers(read):
    (file,) = read(depot_list([listed("a", size=1 << 40)], DEPOT, MANIFEST))
    assert file.size == 1 << 40
    top = 2**64 - 1
    (file,) = read(
        depot_list([listed("a")], 2**32 - 1, top), f"{2**32 - 1}_{top}.manifest"
    )
    assert file.path == "a"


def test_names_outside_utf8(read):
    name = os.fsdecode(b"caf\xe9/\xff.pak")
    (file,) = read(depot_list([listed(name)], DEPOT, MANIFEST))
    assert file.path == name


def test_a_depot_without_files(read):
    assert read(depot_list([], DEPOT, MANIFEST)) == []


def test_fields_and_order_that_a_later_steam_could_write(read):
    fixed = varint(90 << 3 | 1) + bytes(8) + varint(91 << 3 | 5) + bytes(4)
    record = fixed + listed("a.pak", b"x") + field(92, b"new") + field(93, 5)
    data = metadata(DEPOT, MANIFEST) + payload(record) + ENDING
    assert [file.path for file in read(data)] == ["a.pak"]


def test_cut_off_at_any_byte(read):
    data = sample()
    for length in range(len(data)):
        with pytest.raises(DepotListUnreadable):
            read(data[:length])


def test_any_damaged_byte_gives_a_list_or_the_one_error(read):
    data = sample()
    chance = random.Random(1)
    for place in range(len(data)):
        damaged = bytearray(data)
        damaged[place] ^= chance.randrange(1, 256)
        try:
            read(bytes(damaged))
        except DepotListUnreadable:
            pass


PATH = field(1, b"a.pak")
DAMAGED = {
    "nothing": b"",
    "only the end": ENDING,
    "text": b'"AppState"\n{\n}\n',
    "no payload": metadata(DEPOT, MANIFEST) + ENDING,
    "no metadata": payload(listed("a")) + ENDING,
    "no end": payload(listed("a")) + metadata(DEPOT, MANIFEST),
    "bytes after the end": sample() + b"\0",
    "payload twice": payload() + payload() + metadata(DEPOT, MANIFEST) + ENDING,
    "metadata twice": payload() + 2 * metadata(DEPOT, MANIFEST) + ENDING,
    "unknown block": block(0x12345678, b"") + sample(),
    "block that is too long": struct.pack("<II", PAYLOAD, 2**32 - 1) + sample()[8:],
    "block that is too short": struct.pack("<II", PAYLOAD, 3) + sample()[8:],
    "another depot": depot_list([listed("a")], DEPOT + 1, MANIFEST),
    "another manifest": depot_list([listed("a")], DEPOT, MANIFEST + 1),
    "no depot id": payload() + block(METADATA, field(2, MANIFEST)) + ENDING,
    "depot id of another type": payload()
    + block(METADATA, field(1, b"481") + field(2, MANIFEST))
    + ENDING,
    "encrypted names": depot_list([listed("a")], DEPOT, MANIFEST, encrypted=1),
    "signature only": block(SIGNATURE, b"") + ENDING,
    "file that is a number": in_payload(field(1, 5)),
    "path that is a number": in_payload(field(1, field(1, 5))),
    "size that is text": in_payload(field(1, PATH + field(2, b"5"))),
    "flags that are text": in_payload(field(1, PATH + field(3, b"5"))),
    "hash that is a number": in_payload(field(1, PATH + field(5, 5))),
    "chunk that is a number": in_payload(field(1, PATH + field(6, 5))),
    "no path": in_payload(field(1, field(2, 5))),
    "size no drive can hold": in_payload(field(1, PATH + field(2, 2**63))),
    "number over 64 bits": in_payload(field(1, PATH + field(2, 2**64))),
    "endless number": in_payload(b"\xff" * 1000),
    "field 0": in_payload(field(0, 5)),
    "group": in_payload(varint(1 << 3 | 3)),
    "path longer than its file": in_payload(field(1, varint(1 << 3 | 2) + b"\x09abc")),
    "short hash": in_payload(field(1, PATH + field(5, bytes(19)))),
    "long hash": in_payload(field(1, PATH + field(5, bytes(21)))),
    "short hash of the path": in_payload(field(1, PATH + field(4, bytes(19)))),
}


@pytest.mark.parametrize("data", DAMAGED.values(), ids=DAMAGED)
def test_damaged(read, data):
    with pytest.raises(DepotListUnreadable):
        read(data)


@pytest.mark.parametrize(
    "path", ["", "/etc/passwd", "../x", "a/../../x", "a//b", "a/.", "a/", "a\0b"]
)
def test_paths_that_are_not_plainly_inside(read, path):
    with pytest.raises(DepotListUnreadable):
        read(depot_list([listed(path)], DEPOT, MANIFEST))


@pytest.mark.parametrize(
    "name",
    ["481.manifest", "481_x.manifest", "481_1", f"{DEPOT}_{'9' * 5000}.manifest"[:200]],
)
def test_name_that_does_not_tell_the_ids(read, name):
    with pytest.raises(DepotListUnreadable):
        read(sample(), name)


def test_most_files(read, monkeypatch):
    assert depot_module.LARGEST == 64 << 20
    assert depot_module.MOST_FILES == 1_000_000
    monkeypatch.setattr(depot_module, "MOST_FILES", 3)
    assert len(read(depot_list([listed("a")] * 3, DEPOT, MANIFEST))) == 3
    with pytest.raises(DepotListUnreadable):
        read(depot_list([listed("a")] * 4, DEPOT, MANIFEST))


def test_list_that_cannot_be_read(tmp_path, read, monkeypatch):
    path = tmp_path / "481_1.manifest"
    with pytest.raises(DepotListUnreadable) as caught:
        read_depot_list(path)
    assert isinstance(caught.value, EngineError)
    assert isinstance(caught.value.__cause__, FileNotFoundError)
    path.mkdir()
    with pytest.raises(DepotListUnreadable):
        read_depot_list(path)
    monkeypatch.setattr(depot_module, "LARGEST", 100)
    with pytest.raises(DepotListUnreadable):
        read(sample())

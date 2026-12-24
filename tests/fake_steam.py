"""Makes Steam's own files, as the tests need them."""

import hashlib
import os
import struct
from pathlib import Path

USER_SETTINGS, OTHER_USER_SETTINGS, FOLDER, SYMLINK = 1, 2, 64, 512

PAYLOAD, METADATA, SIGNATURE, END = 0x71F617D0, 0x1F4812BE, 0x1B81B817, 0x32C415AB


def varint(number):
    out = bytearray()
    while number > 127:
        out.append(number & 127 | 128)
        number >>= 7
    return bytes([*out, number])


def field(number, value):
    """A protobuf field: a number, or bytes."""
    if isinstance(value, int):
        return varint(number << 3) + varint(value)
    return varint(number << 3 | 2) + varint(len(value)) + value


def block(magic, data):
    return struct.pack("<II", magic, len(data)) + data


def listed(path, content=b"", flags=0, size=None, sha1=None):
    """The record of one file, with every field that Steam writes."""
    name = os.fsencode(path).replace(b"/", b"\\")
    size = len(content) if size is None else size
    sha1 = hashlib.sha1(content).digest() if sha1 is None else sha1
    chunk = (
        field(1, sha1)
        + varint(2 << 3 | 5) + struct.pack("<I", 7)
        + field(3, 0) + field(4, size) + field(5, size)
    )  # fmt: skip
    return (
        field(1, name)
        + field(2, size)
        + field(3, flags)
        + field(4, hashlib.sha1(name.lower()).digest())
        + field(5, sha1)
        + (field(6, chunk) if size else b"")
        + (field(7, b"target") if flags & SYMLINK else b"")
    )


def payload(*records):
    return block(PAYLOAD, b"".join(field(1, record) for record in records))


def metadata(depot, manifest, encrypted=0):
    return block(
        METADATA,
        field(1, depot) + field(2, manifest) + field(3, 1_700_000_000)
        + field(4, encrypted) + field(5, 123) + field(8, 456),
    )  # fmt: skip


def depot_list(records, depot, manifest, encrypted=0):
    return (
        payload(*records)
        + metadata(depot, manifest, encrypted)
        + block(SIGNATURE, field(1, b"s" * 128))
        + struct.pack("<I", END)
    )


def quoted(text):
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def vdf(name, values, depth=0):
    """Nested dicts in Steam's text format."""
    tabs = "\t" * depth
    lines = [f"{tabs}{quoted(name)}", f"{tabs}{{"]
    for key, value in values.items():
        if isinstance(value, dict):
            lines.append(vdf(key, value, depth + 1).rstrip("\n"))
        else:
            lines.append(f"{tabs}\t{quoted(key)}\t\t{quoted(str(value))}")
    return "\n".join([*lines, f"{tabs}}}", ""])


def write_vdf(path, name, values):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(vdf(name, values), "utf-8", "surrogateescape")


class FakeSteam:
    """A Steam folder that is also its first library."""

    def __init__(self, root: Path):
        self.root = root
        (root / "steamapps").mkdir(parents=True)

    def add_libraries(self, *paths):
        folders = {
            str(number): {"path": str(path), "label": "", "apps": {"480": "1"}}
            for number, path in enumerate([self.root, *paths])
        }
        self.write_folders(folders)

    def write_folders(self, folders):
        path = self.root / "steamapps" / "libraryfolders.vdf"
        write_vdf(path, "libraryfolders", folders)

    def add_game(self, appid=480, name="Fake Game", library=None, depots=(), **changes):
        """Write a game's app manifest. depots holds (depot id, manifest id)."""
        state = {
            "appid": appid,
            "Universe": 1,
            "name": name,
            "StateFlags": 4,
            "installdir": name,
            "LastUpdated": 1_700_000_000,
            "SizeOnDisk": 12345,
            "InstalledDepots": {
                str(depot): {"manifest": str(manifest), "size": "1"}
                for depot, manifest in depots
            },
            "UserConfig": {"language": "english"},
            **changes,
        }
        state = {key: value for key, value in state.items() if value is not None}
        library = library or self.root
        path = library / "steamapps" / f"appmanifest_{appid}.acf"
        write_vdf(path, "AppState", state)

    def add_list(self, records, depot=481, manifest=1, library=None, **options):
        folder = (library or self.root) / "depotcache"
        folder.mkdir(exist_ok=True)
        path = folder / f"{depot}_{manifest}.manifest"
        path.write_bytes(depot_list(records, depot, manifest, **options))
        return path

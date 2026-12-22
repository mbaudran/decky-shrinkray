import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "py_modules"))

UPDATED = 1_700_000_000
MB = 1024 * 1024


def vdf_string(value):
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


class FakeSteam:
    """A fake Deck home folder with a Steam root and optional extra libraries."""

    def __init__(self, home):
        self.home = str(home)
        self.root = os.path.join(self.home, ".local", "share", "Steam")
        os.makedirs(os.path.join(self.root, "steamapps", "common"))

    def add_library(self, path):
        os.makedirs(os.path.join(str(path), "steamapps", "common"))
        with open(os.path.join(self.root, "steamapps", "libraryfolders.vdf"), "w", encoding="utf-8") as f:
            f.write('"libraryfolders"\n{\n\t"0"\n\t{\n\t\t"path"\t\t%s\n\t}\n' % vdf_string(self.root))
            f.write('\t"1"\n\t{\n\t\t"path"\t\t%s\n\t\t"apps"\n\t\t{\n\t\t}\n\t}\n}\n' % vdf_string(path))
        return str(path)

    def manifest_path(self, appid, library=None):
        return os.path.join(library or self.root, "steamapps", "appmanifest_%d.acf" % appid)

    def add_game(self, appid, name="Sample Game", installdir="Sample Game", library=None,
                 state_flags=4, last_updated=UPDATED, depots=None):
        library = library or self.root
        lines = ['"appid"\t\t"%d"' % appid, '"name"\t\t%s' % vdf_string(name),
                 '"StateFlags"\t\t"%s"' % state_flags, '"installdir"\t\t%s' % vdf_string(installdir),
                 '"SizeOnDisk"\t\t"12345"']
        if last_updated is not None:
            lines.append('"LastUpdated"\t\t"%d"' % last_updated)
        entries = "".join('\n\t\t%s\n\t\t{\n\t\t\t"name"\t\t"nested"\n\t\t\t"manifest"\t\t%s\n\t\t}'
                          % (vdf_string(depot), vdf_string(manifest)) for depot, manifest in (depots or {}).items())
        lines.append('"InstalledDepots"\n\t{%s\n\t}' % entries)
        with open(self.manifest_path(appid, library), "w", encoding="utf-8") as f:
            f.write('"AppState"\n{\n\t' + "\n\t".join(lines) + "\n}\n")
        game = os.path.join(library, "steamapps", "common", installdir)
        if os.path.basename(installdir) == installdir and installdir not in ("", ".", ".."):
            os.makedirs(game, exist_ok=True)
        return game


def write(path, size=2 * MB, mtime=UPDATED - 100, fill=b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write((fill * size)[:size])
    os.utime(path, (mtime, mtime))
    return path


def snapshot(top):
    """Everything under top: type, inode, size, mtime, mode and contents."""
    result = {}
    for folder, dirs, files in os.walk(top):
        for name in dirs + files:
            path = os.path.join(folder, name)
            st = os.lstat(path)
            rel = os.path.relpath(path, top)
            if os.path.islink(path):
                result[rel] = ("link", os.readlink(path))
            elif os.path.isdir(path):
                result[rel] = ("dir", st.st_mode)
            else:
                with open(path, "rb") as f:
                    result[rel] = ("file", st.st_ino, st.st_size, st.st_mtime_ns, st.st_mode, f.read())
    return result


@pytest.fixture
def steam(tmp_path):
    return FakeSteam(tmp_path / "home")

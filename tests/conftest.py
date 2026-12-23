import os
import stat
from pathlib import Path

import pytest

from shrinkray_engine import methods, recover
from shrinkray_engine.model import FileEntry, Game

LAST_UPDATED = 1_700_000_000


@pytest.fixture
def fake_game(tmp_path):
    """Build a game in a fake Steam library from {path: (content, mtime)}."""

    def build(files, appid=480, name="Fake Game"):
        library = tmp_path / "library"
        install_dir = library / "steamapps" / "common" / name
        install_dir.mkdir(parents=True)
        for path, (content, mtime) in files.items():
            target = install_dir / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            os.utime(target, (mtime, mtime))
        size = sum(len(content) for content, _ in files.values())
        return Game(appid, name, library, install_dir, LAST_UPDATED, size)

    return build


@pytest.fixture
def entries():
    """List a game's files, or only the given ones, as FileEntry."""

    def list_entries(game, *paths):
        root = Path(game.install_dir)
        if not paths:
            paths = sorted(
                str(path.relative_to(root))
                for path in root.rglob("*")
                if path.is_file() and not path.is_symlink()
            )
        found = []
        for path in paths:
            info = os.lstat(root / path)
            mode = stat.S_IMODE(info.st_mode)
            found.append(FileEntry(path, info.st_size, mode, info.st_mtime_ns))
        return found

    return list_entries


@pytest.fixture(autouse=True)
def patient(monkeypatch):
    """A slow computer must not change how often a job asks whether to stop."""
    monkeypatch.setattr(methods, "WAIT", 60)


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    monkeypatch.setattr(recover, "LOOK_DELAY", 0)

"""Finding games, and choosing the files that may be compressed."""

import errno
import gc
import os
import shutil
import sys
import threading
import time
import tracemalloc
from contextlib import suppress
from dataclasses import replace

import pytest
from fake_steam import (
    FOLDER,
    OTHER_USER_SETTINGS,
    SYMLINK,
    USER_SETTINGS,
    FakeSteam,
    listed,
    vdf,
)
from test_pack import MB, OLD, content, never, on_disk, quiet
from test_unpack import assert_restored, attributes

from shrinkray_engine import pack as pack_module
from shrinkray_engine import scan as scan_module
from shrinkray_engine.kit import kit_files
from shrinkray_engine.methods import METHODS
from shrinkray_engine.model import (
    AppManifestUnreadable,
    BadInput,
    Busy,
    ChangeReason,
    DriveError,
    FileEntry,
    Game,
    InstallFolderMissing,
    LibraryMissing,
    SourceChanged,
    UnsafePath,
    UnsupportedDrive,
)
from shrinkray_engine.pack import continue_pack, pack
from shrinkray_engine.scan import (
    MIN_SIZE,
    Candidates,
    candidate_files,
    check_files,
    find_games,
    find_libraries,
    read_game,
    scan_library,
)
from shrinkray_engine.store import Store, store_dir
from shrinkray_engine.unpack import unpack
from shrinkray_engine.vdf import LARGEST, BadVdf, parse_vdf, read_vdf

GAME_FILE = content(1, MB)
SAVE = content(2, MB)


@pytest.fixture
def steam(tmp_path):
    return FakeSteam(tmp_path / "Steam")


@pytest.fixture
def install(steam):
    """Put files on the drive and in Steam's list, and find the game."""

    def build(on_drive, *lists, library=None):
        library = library or steam.root
        folder = library / "steamapps" / "common" / "Fake Game"
        folder.mkdir(parents=True)
        for path, body in on_drive.items():
            target = folder / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
            os.utime(target, (OLD, OLD))
        depots = [(481 + number, 1) for number in range(len(lists))]
        for (depot, manifest), records in zip(depots, lists):
            if records is not None:
                steam.add_list(records, depot, manifest)
        steam.add_game(depots=depots, library=library)
        (game,) = find_games(library)
        return game

    return build


def candidates(game, steam):
    return candidate_files(game, steam.root)


def paths(files):
    return [file.path for file in files]


def choose(game, steam):
    """What candidate_files and check_files let through, together."""
    return paths(check_files(game, candidates(game, steam).files, quiet, never))


def keeps_case(folder):
    (folder / "case").touch()
    (folder / "CASE").touch()
    return len([name for name in os.listdir(folder) if name.lower() == "case"]) == 2


# Steam's text format


def test_vdf():
    text = '"Root"\n{\n\t"Name"\t\t"a \\"b\\" \\\\ c"\n\t"Sub" { "x" "{ }" }\n\t"empty" ""\n}\n'
    assert parse_vdf(text) == {
        "root": {"name": 'a "b" \\ c', "sub": {"x": "{ }"}, "empty": ""}
    }
    assert parse_vdf(vdf("a", {'q"\\': {"é": "ü"}})) == {"a": {'q"\\': {"é": "ü"}}}
    assert parse_vdf("") == {}


@pytest.mark.parametrize(
    "text",
    ['"a"', '"a" {', '"a" "b" }', "{ }", '"a" { "b" }', '"a" "b', "a b", "\0", "}"],
)
def test_damaged_vdf(text):
    with pytest.raises(BadVdf):
        parse_vdf(text)


def test_vdf_with_very_deep_folders():
    parse_vdf('"a" {' * 100_000 + "}" * 100_000)


def peak_of(work):
    """The most memory that some work takes, in bytes."""
    tracemalloc.start()
    try:
        with suppress(BadVdf):
            work()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("end", ['"}', ""], ids=["whole", "cut off"])
@pytest.mark.parametrize("part", ["x", "\\\\", '\\"', "\\x", "x\\n", " ", "é"])
def test_the_longest_text(tmp_path, part, end):
    """Its memory and time grow with its length, and no faster."""
    path = tmp_path / "long.vdf"
    size = LARGEST - 100
    text = part * (size // len(part.encode()))
    path.write_text('"a" { "b" "' + text + end, "utf-8")
    start = time.process_time()
    with suppress(BadVdf):
        read_vdf(path)
    assert time.process_time() - start < 5
    assert peak_of(lambda: read_vdf(path)) < 200 * MB


def test_a_text_that_is_too_long(tmp_path):
    path = tmp_path / "long.vdf"
    path.write_bytes(b" " * LARGEST)
    assert read_vdf(path) == {}
    path.write_bytes(b" " * (LARGEST + 1))
    with pytest.raises(BadVdf):
        read_vdf(path)


# Libraries


def test_libraries(steam, tmp_path):
    card = tmp_path / 'a card\'s "é" \\ name'
    unplugged = tmp_path / "unplugged"
    (card / "steamapps").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(card)
    steam.add_libraries(card, unplugged, link)
    assert find_libraries(steam.root) == [steam.root, card]


def test_libraries_when_steams_list_is_no_use(steam):
    assert find_libraries(steam.root) == [steam.root]
    steam.write_folders({"0": "text", "1": {}, "2": {"path": {}}, "3": {"path": "."}})
    assert find_libraries(steam.root) == [steam.root]
    steam.write_folders({"0": {"path": "/a\0b"}})
    assert find_libraries(steam.root) == [steam.root]
    (steam.root / "steamapps" / "libraryfolders.vdf").write_text('"libraryfolders" {')
    assert find_libraries(steam.root) == [steam.root]


def test_a_library_of_someone_else(steam, tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root may read everything")
    private = tmp_path / "private"
    (private / "card" / "steamapps").mkdir(parents=True)
    steam.add_libraries(private / "card")
    private.chmod(0)
    try:
        assert find_libraries(steam.root) == [steam.root]
    finally:
        private.chmod(0o755)


def test_no_steam(tmp_path):
    assert find_libraries(tmp_path) == []


# Games


def test_games(steam):
    name = 'Jeu d\'été "2" \\ -x'
    folder = "-Jeu d'été"
    steam.add_game(500, name, installdir=folder, depots=[(502, 7), (501, 2**64 - 1)])
    steam.add_game(480, StateFlags=1026)
    first, second = find_games(steam.root)
    common = steam.root / "steamapps" / "common"
    assert first == Game(
        480,
        "Fake Game",
        steam.root,
        common / "Fake Game",
        1_700_000_000,
        12345,
        1026,
        (),
    )
    assert second == Game(
        500,
        name,
        steam.root,
        common / folder,
        1_700_000_000,
        12345,
        4,
        ((501, 2**64 - 1), (502, 7)),
    )


@pytest.mark.parametrize(
    ("appid", "name", "folder"),
    [
        (1, "Proton 9.0", "Proton 9.0 (Beta)"),
        (2, "Proton Experimental", "Proton - Experimental"),
        (3, "Proton EasyAntiCheat Runtime", "Proton EasyAntiCheat Runtime"),
        (4, "Steam Linux Runtime 3.0 (sniper)", "SteamLinuxRuntime_sniper"),
        (228980, "Steamworks Common Redistributables", "Steamworks Shared"),
        (5, "Another name", "Steamworks Shared"),
        (6, "Another name", "SteamLinuxRuntime_4"),
    ],
)
def test_what_games_need_is_no_game(steam, appid, name, folder):
    steam.add_game(appid, name, installdir=folder)
    steam.add_game(500, "Protonium", installdir="Proton Racer")
    assert [game.appid for game in find_games(steam.root)] == [500]


@pytest.mark.parametrize(
    "folder", ["..", ".", "", "../x", "/etc", "a/b", "a/../../..", None, {"a": "b"}]
)
def test_install_folder_that_escapes(steam, folder):
    steam.add_game(500, installdir=folder)
    assert find_games(steam.root) == []


def test_app_manifests_that_are_no_use(steam):
    steam.add_game(480)
    good = steam.root / "steamapps" / "appmanifest_480.acf"
    text = good.read_text()
    good.with_name("appmanifest_481.acf").write_text(text)  # another app's
    good.with_name("appmanifest_x.acf").write_text(text)
    good.with_name("appmanifest_480.acf.tmp").write_text(text)
    good.with_name("appmanifest_482.acf").write_text(text[:-3])
    good.with_name("appmanifest_483.acf").write_bytes(b"")
    good.with_name("appmanifest_484.acf").mkdir()
    good.with_name("appmanifest_485.acf").write_text('"AppState" "text"')
    assert [game.appid for game in find_games(steam.root)] == [480]


@pytest.mark.parametrize("value", [None, "", "-1", "x", "٣", "9" * 5000, {"a": "b"}])
def test_numbers_that_are_none(steam, value):
    changes = dict.fromkeys(["StateFlags", "LastUpdated", "SizeOnDisk"], value)
    steam.add_game(**changes)
    (game,) = find_games(steam.root)
    assert (game.state_flags, game.last_updated, game.size) == (0, 0, 0)


def test_depots_that_make_no_sense(steam, install):
    """One without a usable manifest id is a depot whose list is missing."""
    depots = {"7": {"manifest": "x"}, "8": "text", "x": {"manifest": "1"}, "6": {}}
    install({"a.pak": GAME_FILE})
    steam.add_game(InstalledDepots=depots)
    (game,) = find_games(steam.root)
    assert candidates(game, steam) == Candidates([], [6, 7, 8])
    steam.add_game(InstalledDepots="text")
    (game,) = find_games(steam.root)
    assert game.depots == ()
    assert candidates(game, steam) == Candidates([], [])


def test_games_of_a_library_that_is_gone(tmp_path):
    with pytest.raises(LibraryMissing):
        find_games(tmp_path / "card")


def test_an_app_manifest_that_is_half_written_is_not_missing(steam):
    """Or a game would look uninstalled whenever Steam writes about it."""
    steam.add_game(480)
    steam.add_game(500, "Proton 9.0")
    path = steam.root / "steamapps" / "appmanifest_480.acf"
    text = path.read_text()
    path.with_name("appmanifest_481.acf").write_text(text[:40])
    path.with_name("appmanifest_482.acf").write_bytes(b"")
    path.with_name("appmanifest_483.acf").write_text(text)  # another app's
    found = scan_library(steam.root)
    assert found.games == find_games(steam.root)
    assert found.listed == {480, 481, 482, 483, 500}
    assert found.unreadable == {481, 482, 483}


def test_reading_one_game(steam):
    steam.add_game(480, depots=[(481, 7)])
    steam.add_game(500, "Proton 9.0")
    assert read_game(steam.root, 480) == find_games(steam.root)[0]
    assert read_game(steam.root, 500) is None
    assert read_game(steam.root, 501) is None
    path = steam.root / "steamapps" / "appmanifest_480.acf"
    path.write_text(path.read_text()[:-3])
    with pytest.raises(AppManifestUnreadable):
        read_game(steam.root, 480)


def test_reading_one_game_of_a_library_that_is_gone(tmp_path):
    with pytest.raises(LibraryMissing):
        read_game(tmp_path / "card", 480)


def test_a_library_that_goes_away_while_it_is_read(steam, monkeypatch):
    """Its games are not uninstalled then."""
    steam.add_game(480)
    list_folder = os.listdir

    def pull_card(path):
        names = list_folder(path)
        (steam.root / "steamapps").rename(steam.root / "gone")
        return names

    monkeypatch.setattr(os, "listdir", pull_card)
    with pytest.raises(LibraryMissing):
        scan_library(steam.root)


# Choosing


def test_what_a_candidate_tells(steam, install):
    game = install({"data/b.pak": GAME_FILE, "a.pak": SAVE}, [
        listed("data", flags=FOLDER),
        listed("data/b.pak", GAME_FILE),
        listed("a.pak", SAVE),
    ])  # fmt: skip
    (game.install_dir / "a.pak").chmod(0o755)
    first, second = candidates(game, steam).files
    assert (first.path, second.path) == ("a.pak", "data/b.pak")
    assert (first.size, first.mode, first.mtime_ns) == (MB, 0o755, OLD * 10**9)
    assert len(first.sha1s) == 1
    assert first.inode is first.ctime_ns is None


def test_smallest_size(steam, install):
    assert MIN_SIZE == 1_048_576
    data = {"small.pak": b"x" * 1_048_575, "large.pak": b"x" * 1_048_576}
    game = install(data, [listed(path, body) for path, body in data.items()])
    assert choose(game, steam) == ["large.pak"]


def test_a_save_that_steam_does_not_list(steam, install):
    save = content(3, 5 * MB)
    game = install({"a.pak": GAME_FILE, "save.dat": save}, [listed("a.pak", GAME_FILE)])
    os.utime(game.install_dir / "save.dat", (1, 1))
    assert paths(candidates(game, steam).files) == ["a.pak"]
    assert choose(game, steam) == ["a.pak"]


def test_a_listed_file_that_a_save_overwrote(steam, install):
    """With the same size and time, only the content tells."""
    data = {"a.pak": GAME_FILE, "slot.dat": GAME_FILE}
    game = install(data, [listed(path, body) for path, body in data.items()])
    (game.install_dir / "slot.dat").write_bytes(SAVE)
    os.utime(game.install_dir / "slot.dat", (OLD, OLD))
    assert paths(candidates(game, steam).files) == ["a.pak", "slot.dat"]
    assert choose(game, steam) == ["a.pak"]


def test_a_listed_file_with_another_size(steam, install):
    game = install({"a.pak": GAME_FILE + b"x"}, [listed("a.pak", GAME_FILE)])
    assert candidates(game, steam).files == []


@pytest.mark.parametrize("flag", [USER_SETTINGS, OTHER_USER_SETTINGS, 32 | 1])
@pytest.mark.parametrize("other_depot", [False, True])
@pytest.mark.parametrize("spelling", ["user/a.cfg", "User/A.cfg"])
def test_user_settings(steam, install, flag, other_depot, spelling):
    settings = listed(spelling, GAME_FILE, flags=flag)
    normal = listed("user/a.cfg", GAME_FILE)
    lists = [[normal], [settings]] if other_depot else [[settings]]
    game = install({"user/a.cfg": GAME_FILE}, *lists)
    assert candidates(game, steam) == Candidates([], [])


def test_user_settings_with_another_size(steam, install):
    """It stays protected when a game has changed it."""
    settings = listed("a.cfg", b"short", flags=USER_SETTINGS)
    game = install({"a.cfg": GAME_FILE}, [settings], [listed("a.cfg", GAME_FILE)])
    assert candidates(game, steam).files == []


def test_links(steam, install, tmp_path):
    names = ["symlink", "hard", "in/linked", "folder", "listed as link", "a.pak"]
    records = [listed(name, GAME_FILE) for name in names[:3] + names[-1:]]
    records.append(listed("folder", GAME_FILE, flags=FOLDER))
    records.append(listed("listed as link", GAME_FILE, flags=SYMLINK))
    game = install(
        dict.fromkeys(["a.pak", "folder", "listed as link"], GAME_FILE), records
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    for name in ("linked", "hard", "symlink"):
        (outside / name).write_bytes(GAME_FILE)
    (game.install_dir / "in").symlink_to(outside)
    (game.install_dir / "symlink").symlink_to(outside / "symlink")
    os.link(outside / "hard", game.install_dir / "hard")
    assert paths(candidates(game, steam).files) == ["a.pak"]
    assert choose(game, steam) == ["a.pak"]


def test_a_depot_without_a_list(steam, install):
    data = {"a.pak": GAME_FILE, "dlc.pak": GAME_FILE}
    game = install(data, [listed("a.pak", GAME_FILE)], None)
    found = candidates(game, steam)
    assert paths(found.files) == ["a.pak"]
    assert found.missing_lists == [482]


@pytest.mark.parametrize("damage", ["cut off", "encrypted", "another's"])
def test_a_depot_with_a_bad_list(steam, install, damage):
    data = {"a.pak": GAME_FILE, "dlc.pak": GAME_FILE}
    records = [listed("dlc.pak", GAME_FILE)]
    game = install(data, [listed("a.pak", GAME_FILE)], records)
    path = steam.root / "depotcache" / "482_1.manifest"
    if damage == "cut off":
        path.write_bytes(path.read_bytes()[:-1])
    elif damage == "encrypted":
        steam.add_list(records, 482, 1, encrypted=1)
    else:
        steam.add_list(records, 483, 1).rename(path)
    found = candidates(game, steam)
    assert (paths(found.files), found.missing_lists) == (["a.pak"], [482])


@pytest.mark.parametrize("in_steam", ["nothing", "a damaged list"])
def test_a_list_in_the_librarys_own_folder(steam, install, tmp_path, in_steam):
    card = tmp_path / "card"
    game = install({"a.pak": GAME_FILE}, None, library=card)
    steam.add_list([listed("a.pak", GAME_FILE)], library=card)
    if in_steam != "nothing":
        path = steam.add_list([])
        path.write_bytes(path.read_bytes()[:-1])
    found = candidates(game, steam)
    assert (paths(found.files), found.missing_lists) == (["a.pak"], [])


def test_a_path_in_two_depots(steam, install):
    """Either depot may have put it there. The rest of the list has no say."""
    data = {"first": GAME_FILE, "second": SAVE, "neither": content(3, MB)}
    game = install(
        data,
        [listed(name, GAME_FILE) for name in data],
        [listed(name, SAVE) for name in data],
    )
    assert paths(candidates(game, steam).files) == ["first", "neither", "second"]
    assert choose(game, steam) == ["first", "second"]


def test_another_spelling(steam, install):
    game = install(
        {"Data/Été/A.pak": GAME_FILE, "Data/b.pak": GAME_FILE},
        [listed("data/été/a.PAK", GAME_FILE)],
        [listed("DATA/b.pak", GAME_FILE)],
    )
    assert choose(game, steam) == ["Data/b.pak", "Data/Été/A.pak"]


def test_two_files_that_differ_only_by_case(steam, install, tmp_path):
    if not keeps_case(tmp_path):
        pytest.skip("this drive ignores case")
    data = {
        "Data/a.pak": GAME_FILE,
        "data/a.pak": GAME_FILE,
        "b.pak": GAME_FILE,
        "B.pak": SAVE,
        "Data/c.pak": GAME_FILE,
    }
    game = install(data, [listed(path, body) for path, body in data.items()])
    assert choose(game, steam) == ["Data/c.pak"]


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS refuses such names")
def test_names_outside_utf8(steam, install):
    name = os.fsdecode(b"caf\xe9/\xff.pak")
    game = install({name: GAME_FILE}, [listed(name, GAME_FILE)])
    assert choose(game, steam) == [name]


def test_a_backslash_in_a_name_is_no_folder(steam, install):
    game = install({"data\\a.pak": GAME_FILE}, [listed("data/a.pak", GAME_FILE)])
    assert candidates(game, steam).files == []


def test_a_folder_that_cannot_be_read(steam, install, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("root may read everything")
    data = {"a.pak": GAME_FILE, "secret/b.pak": GAME_FILE}
    game = install(data, [listed(path, body) for path, body in data.items()])
    (game.install_dir / "secret").chmod(0)
    try:
        assert choose(game, steam) == ["a.pak"]
    finally:
        (game.install_dir / "secret").chmod(0o755)


def test_folder_or_library_that_is_gone(steam, install):
    game = install({"a.pak": GAME_FILE}, [listed("a.pak", GAME_FILE)])
    files = candidates(game, steam).files
    shutil.rmtree(game.install_dir)
    for call in (lambda: candidates(game, steam), lambda: check(game, files)):
        with pytest.raises(InstallFolderMissing):
            call()
    shutil.rmtree(game.library)
    for call in (lambda: candidates(game, steam), lambda: check(game, files)):
        with pytest.raises(LibraryMissing):
            call()


def test_card_that_is_taken_out_while_choosing(steam, install, monkeypatch):
    """What could not be found then must not look like a game without files."""
    game = install({"a.pak": GAME_FILE}, [listed("a.pak", GAME_FILE)])
    real = scan_module.read_depot_list

    def then_gone(path):
        files = real(path)
        game.library.rename(game.library.with_name("taken out"))
        return files

    monkeypatch.setattr(scan_module, "read_depot_list", then_gone)
    with pytest.raises(LibraryMissing):
        candidates(game, steam)


def test_install_folder_that_is_a_link(steam, install, tmp_path):
    game = install({"a.pak": GAME_FILE}, [listed("a.pak", GAME_FILE)])
    game.install_dir.rename(tmp_path / "elsewhere")
    game.install_dir.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(UnsafePath):
        candidates(game, steam)


def test_choosing_is_quick_and_reads_no_game_file(steam, install, monkeypatch):
    game = install({"a.pak": GAME_FILE}, [listed("a.pak", GAME_FILE)])
    (game.install_dir / "a.pak").chmod(0)
    assert paths(candidates(game, steam).files) == ["a.pak"]
    assert not (game.library / "steamapps" / ".shrinkray").exists()


# The drive


def mounted(tmp_path, monkeypatch, kind, device=None):
    number = os.stat(tmp_path).st_dev
    device = device or f"{os.major(number)}:{os.minor(number)}"
    table = tmp_path / "mountinfo"
    table.write_text(
        "22 1 0:21 / /proc rw,nosuid shared:5 - proc proc rw\n"
        f"90 1 {device} / /run/media/a\\040card rw shared:9 master:1 - {kind} /dev/x rw\n"
        "damaged line\n"
    )
    monkeypatch.setattr(scan_module, "MOUNTS", table)


@pytest.mark.parametrize(
    "kind", ["exfat", "ntfs", "ntfs3", "fuseblk", "fuse.exfat", "vfat"]
)
def test_drive_with_coarse_times(steam, install, tmp_path, monkeypatch, kind):
    game = install({"a.pak": GAME_FILE}, [listed("a.pak", GAME_FILE)])
    files = candidates(game, steam).files
    mounted(tmp_path, monkeypatch, kind)
    for call in (lambda: candidates(game, steam), lambda: check(game, files)):
        with pytest.raises(UnsupportedDrive, match="exFAT or NTFS") as caught:
            call()
        assert kind in str(caught.value)


@pytest.mark.parametrize("kind", ["ext4", "btrfs", "f2fs", "fuse.sshfs"])
def test_other_drives(steam, install, tmp_path, monkeypatch, kind):
    game = install({"a.pak": GAME_FILE}, [listed("a.pak", GAME_FILE)])
    mounted(tmp_path, monkeypatch, kind)
    assert choose(game, steam) == ["a.pak"]


def test_drive_that_is_not_known(steam, install, tmp_path, monkeypatch):
    game = install({"a.pak": GAME_FILE}, [listed("a.pak", GAME_FILE)])
    mounted(tmp_path, monkeypatch, "exfat", device="999:999")
    assert choose(game, steam) == ["a.pak"]
    monkeypatch.setattr(scan_module, "MOUNTS", tmp_path / "nothing")
    assert choose(game, steam) == ["a.pak"]


@pytest.mark.parametrize("coarse", ["the game's folder", "the library"])
def test_the_drive_that_counts_is_the_games(
    steam, install, tmp_path, monkeypatch, coarse
):
    """steamapps, common or the game's folder can be on another drive."""
    game = install({"a.pak": GAME_FILE}, [listed("a.pak", GAME_FILE)])
    files = candidates(game, steam).files
    other = os.makedev(77, 7)
    real = os.stat

    def stat(path, *args, **kwargs):
        info = real(path, *args, **kwargs)
        if path != game.install_dir:
            return info
        return os.stat_result([*info[:2], other, *info[3:]])

    monkeypatch.setattr(os, "stat", stat)
    if coarse == "the library":
        mounted(tmp_path, monkeypatch, "exfat")
        assert paths(candidates(game, steam).files) == ["a.pak"]
        assert paths(check(game, files)) == ["a.pak"]
        return
    mounted(tmp_path, monkeypatch, "exfat", device="77:7")
    for call in (lambda: candidates(game, steam), lambda: check(game, files)):
        with pytest.raises(UnsupportedDrive, match="Fake Game"):
            call()


# The check


def check(game, files, progress=quiet, should_stop=never):
    return check_files(game, files, progress, should_stop)


@pytest.fixture
def several(steam, install):
    """Ten files of 1 to 3 MB, and their candidates."""
    data = {f"{n}.pak": content(n, (n % 3 + 1) * MB + n) for n in range(10)}
    game = install(data, [listed(path, body) for path, body in data.items()])
    return game, candidates(game, steam).files


def test_what_a_checked_file_tells(several):
    game, files = several
    before = attributes(game)
    checked = check(game, files)
    for old, new in zip(files, checked, strict=True):
        info = os.lstat(game.install_dir / old.path)
        assert new == replace(old, inode=info.st_ino, ctime_ns=info.st_ctime_ns)
    assert attributes(game) == before


def test_progress(several):
    game, files = several
    (game.install_dir / "1.pak").unlink()
    (game.install_dir / "2.pak").write_bytes(content(99, files[2].size))
    told = []
    mine = threading.get_ident()

    def progress(done, total):
        assert threading.get_ident() == mine
        told.append((done, total))

    assert len(check(game, files, progress)) == 8
    size = sum(file.size for file in files)
    done = [each for each, _ in told]
    assert done == sorted(done)
    assert told[-1] == (size, size)
    assert {total for _, total in told} == {size}
    assert max(b - a for a, b in zip([0, *done], done)) <= 3 * MB + 10
    assert len(done) >= 20


def test_nothing_to_check(several):
    game, _ = several
    assert check(game, []) == []


def test_stopping_at_any_moment(several):
    game, files = several
    asked = 0

    def count():
        nonlocal asked
        asked += 1
        return False

    assert check(game, files, should_stop=count)
    assert asked >= 20
    threads = threading.active_count()
    for allowed in range(asked):
        left = iter(range(allowed))
        stop = lambda: next(left, None) is None  # noqa: E731
        assert check(game, files, should_stop=stop) is None
    assert threading.active_count() == threads


def test_pausing(steam, install, monkeypatch):
    """While progress blocks, no more than what was under way is read."""
    data = {f"{n}.pak": content(n, 16 * MB) for n in range(6)}
    game = install(data, [listed(path, body) for path, body in data.items()])
    files = candidates(game, steam).files
    read = []
    real = scan_module.Originals.read

    def counting(self, piece):
        for block in real(self, piece):
            read.append(len(block))
            yield block

    monkeypatch.setattr(scan_module.Originals, "read", counting)
    pauses = []

    def progress(done, total):
        if len(pauses) < 3 and done >= (len(pauses) + 1) * 20 * MB:
            time.sleep(0.1)
            pauses.append(sum(read) - done)
            with pytest.raises(Busy):
                check(game, files)

    assert check(game, files, progress) == check(game, files)
    assert len(pauses) == 3
    assert all(ahead <= scan_module.FILES_AT_ONCE * MB for ahead in pauses)


@pytest.mark.parametrize(
    "change", ["gone", "written", "touched", "symlink", "hard link"]
)
@pytest.mark.parametrize("moment", ["before", "during"])
def test_file_that_changes_is_left_out(steam, install, tmp_path, change, moment):
    data = {"a.pak": content(1, 12 * MB), "b.pak": GAME_FILE}
    game = install(data, [listed(path, body) for path, body in data.items()])
    files = candidates(game, steam).files
    target = game.install_dir / "a.pak"
    left = [True]

    def alter(done=0, total=0):
        if not left:
            return
        left.clear()
        if change == "touched":
            os.utime(target, (OLD + 1, OLD + 1))
        elif change == "written":
            with open(target, "r+b") as file:
                file.write(b"save")
            os.utime(target, (OLD, OLD))
        elif change == "hard link":
            os.link(target, tmp_path / "other")
        else:
            target.rename(tmp_path / "elsewhere")
            if change == "symlink":
                target.symlink_to(tmp_path / "elsewhere")

    if moment == "before":
        alter()
    assert paths(check(game, files, alter)) == ["b.pak"]


def test_files_that_were_never_a_candidate(several, tmp_path):
    """Without a hash to compare with, or outside the game, nothing gets through."""
    game, files = several
    unknown = replace(files[0], sha1s=())
    (tmp_path / "outside.pak").write_bytes(GAME_FILE)
    folder = os.path.relpath(tmp_path, game.install_dir)
    outside = replace(files[1], path=f"{folder}/outside.pak", size=MB)
    assert check(game, [unknown, outside, files[2]], quiet) == check(game, [files[2]])


def test_file_that_may_not_be_read(several):
    if os.geteuid() == 0:
        pytest.skip("root may read everything")
    game, files = several
    (game.install_dir / files[0].path).chmod(0)
    assert paths(check(game, files)) == paths(files[1:])


def test_drive_with_a_fault(several, monkeypatch):
    game, files = several

    def read(self, piece):
        raise OSError(errno.EIO, "fault")
        yield

    monkeypatch.setattr(scan_module.Originals, "read", read)
    with pytest.raises(DriveError):
        check(game, files)


@pytest.mark.parametrize("end", ["error in progress", "error while reading", "stop"])
def test_no_file_stays_open(several, monkeypatch, end):
    """Not even while the caller holds the error: a card could not be ejected."""
    game, files = several
    opened = []

    def noting(*args):
        opened.append(open(*args))
        return opened[-1]

    monkeypatch.setattr(pack_module, "open", noting, raising=False)
    real = scan_module.Originals.read

    def read(self, piece):
        for block in real(self, piece):
            yield block
            if end == "error while reading" and piece.file["path"] == "1.pak":
                raise OSError(errno.EIO, "fault")

    monkeypatch.setattr(scan_module.Originals, "read", read)

    def progress(done, total):
        if end == "error in progress":
            raise RuntimeError("from the caller")

    gc.disable()
    try:
        if end == "stop":
            assert check(game, files, should_stop=lambda: len(opened) > 3) is None
        else:
            with pytest.raises((RuntimeError, DriveError)) as held:
                check(game, files, progress)
            assert held.value.__traceback__
        assert len(opened) > 1
        assert [file.name for file in opened if not file.closed] == []
    finally:
        gc.enable()


def test_card_that_is_taken_out(several):
    game, files = several

    def progress(done, total):
        if game.library.exists():
            game.library.rename(game.library.with_name("taken out"))

    with pytest.raises(LibraryMissing):
        check(game, files, progress)


def test_busy(several):
    game, files = several
    with Store(store_dir(game)).lock():
        with pytest.raises(Busy):
            check(game, files)


# From the check to pack


def compress(game, files, progress=quiet):
    return pack(game, files, METHODS["fast"], None, progress, never, 2 * MB)


def test_pack_refuses_files_that_were_not_checked(several):
    game, files = several
    with pytest.raises(BadInput):
        compress(game, files)
    assert not store_dir(game).exists()


@pytest.mark.parametrize("change", ["overwritten", "replaced", "touched"])
@pytest.mark.parametrize("moment", ["before", "during"])
def test_file_touched_between_the_check_and_pack(several, tmp_path, change, moment):
    """Its size and time are as they were, and still it is not taken."""
    game, files = several
    checked = check(game, files)
    target = game.install_dir / "9.pak"
    save = content(77, target.stat().st_size)
    ctime = os.lstat(target).st_ctime_ns

    def alter(done=0, total=0):
        if done or os.lstat(target).st_ctime_ns != ctime:
            return
        while os.lstat(target).st_ctime_ns == ctime:  # some drives have slow clocks
            if change == "replaced":
                (tmp_path / "new").write_bytes(save)
                os.replace(tmp_path / "new", target)
            elif change == "overwritten":
                target.write_bytes(save)
            os.utime(target, (OLD, OLD))

    if moment == "before":
        alter()
    with pytest.raises(SourceChanged) as caught:
        compress(game, checked, alter if moment == "before" else lambda d, t: alter())
    assert (caught.value.path, caught.value.reason) == ("9.pak", ChangeReason.UPDATED)
    assert target.stat().st_mtime == OLD
    if change != "touched":
        assert target.read_bytes() == save
    if moment == "before":
        assert not store_dir(game).exists()


@pytest.mark.parametrize("method", METHODS)
def test_round_trip_from_steams_files(steam, install, method):
    """All that is no game file stays as it is, and all else comes back."""
    data = {
        "Data/a b.pak": content(1, 3 * MB + 5),
        "Data/deep/-é'.pak": content(2, MB),
        "small.txt": b"small",
        "save.dat": SAVE,
        "Data/slot": SAVE,
        "user.cfg": GAME_FILE,
    }
    game = install(
        data,
        [
            listed("data/a b.pak", data["Data/a b.pak"]),
            listed("data/slot", GAME_FILE),
            listed("small.txt", b"small"),
            listed("user.cfg", GAME_FILE, flags=USER_SETTINGS),
        ],
        [listed("Data/deep/-é'.pak", data["Data/deep/-é'.pak"])],
    )
    before = attributes(game)
    chosen = ["Data/a b.pak", "Data/deep/-é'.pak"]
    checked = check(game, candidates(game, steam).files)
    assert paths(checked) == chosen
    assert pack(game, checked, METHODS[method], None, quiet, never, 2 * MB).completed
    left = {path: body for path, body in data.items() if path not in chosen}
    assert on_disk(game) == left
    assert paths(candidates(game, steam).files) == ["Data/slot"]
    assert unpack(game, None, quiet, never)
    assert_restored(game, data, before)
    assert choose(game, steam) == chosen


def test_continuing_after_a_stop(several):
    """A later run no longer knows the inodes, and does not need them."""
    game, files = several
    checked = check(game, files)
    calls = iter(range(100))
    options = METHODS["fast"], None, quiet, lambda: next(calls) >= 9, 2 * MB
    assert not pack(game, checked, *options).completed
    assert continue_pack(game, None, quiet, never).completed
    assert on_disk(game) == {}


def test_the_kit_has_no_use_for_scanning(several):
    game, _ = several
    manifest = {"name": "a", "appid": 480, "method": "fast"}
    kit = set(kit_files(Store(store_dir(game)), manifest, None))
    assert "shrinkray_engine/unpack.py" in kit
    for module in ("depot", "scan", "vdf"):
        assert f"shrinkray_engine/{module}.py" not in kit


def test_old_callers_need_no_new_fields():
    file = FileEntry("a", 1, 0o644, 0)
    assert (file.sha1s, file.inode, file.ctime_ns) == ((), None, None)
    game = Game(1, "a", "b", "c", 0, 0)
    assert (game.state_flags, game.depots) == (0, ())

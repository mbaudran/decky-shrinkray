import json
import os

import pytest

import probe_core
from conftest import MB, UPDATED, snapshot, write


def aside(library, appid):
    return os.path.join(library, "steamapps", ".shrinkray-probe", str(appid))


def standard_game(steam, appid=10, **kwargs):
    game = steam.add_game(appid, **kwargs)
    write(os.path.join(game, "data", "pak0.bin"), fill=b"a")
    write(os.path.join(game, "data", "deep", "er", "pak1.bin"), fill=b"b")
    write(os.path.join(game, "game.exe"), fill=b"c")
    write(os.path.join(game, "settings.ini"), size=200)
    write(os.path.join(game, "saves", "slot1.sav"), mtime=UPDATED + 3600, fill=b"s")
    return game


# --- round trip ---

def test_move_aside_then_put_back_leaves_tree_identical(steam):
    game = standard_game(steam)
    before = snapshot(game)

    moved = probe_core.move_aside(steam.home, 10)
    assert moved["moved"] == 3
    assert moved["moved_bytes"] == 6 * MB
    assert not os.path.exists(os.path.join(game, "game.exe"))
    assert os.path.exists(os.path.join(aside(steam.root, 10), "files", "data", "deep", "er", "pak1.bin"))

    result = probe_core.put_back(steam.home, 10)
    assert result["restored"] == 3
    assert result["complete"] is True
    assert result["conflicts"] == [] and result["errors"] == []
    assert snapshot(game) == before
    assert not os.path.exists(os.path.join(aside(steam.root, 10), "files"))


def test_move_aside_keeps_folders_small_files_and_newer_files(steam):
    game = standard_game(steam)
    probe_core.move_aside(steam.home, 10)
    assert os.path.isdir(os.path.join(game, "data", "deep", "er"))
    assert os.path.isfile(os.path.join(game, "settings.ini"))
    assert os.path.isfile(os.path.join(game, "saves", "slot1.sav"))


@pytest.mark.parametrize("size,moves", [(MB - 1, 0), (MB, 1)])
def test_size_boundary(steam, size, moves):
    game = steam.add_game(10)
    write(os.path.join(game, "f.bin"), size=size)
    assert probe_core.move_aside(steam.home, 10)["moved"] == moves


@pytest.mark.parametrize("mtime,moves", [(UPDATED, 1), (UPDATED + 1, 0)])
def test_mtime_boundary(steam, mtime, moves):
    game = steam.add_game(10)
    write(os.path.join(game, "f.bin"), mtime=mtime)
    assert probe_core.move_aside(steam.home, 10)["moved"] == moves


def test_symlinks_and_hard_links_are_untouched(steam, tmp_path):
    game = steam.add_game(10)
    outside = write(str(tmp_path / "outside" / "big.bin"))
    os.symlink(outside, os.path.join(game, "link.bin"))
    os.symlink(os.path.dirname(outside), os.path.join(game, "linkdir"))
    first = write(os.path.join(game, "hard1.bin"))
    os.link(first, os.path.join(game, "hard2.bin"))
    before = snapshot(game)

    assert probe_core.move_aside(steam.home, 10)["moved"] == 0
    assert snapshot(game) == before
    assert os.path.exists(outside)


def test_awkward_names(steam, tmp_path):
    library = steam.add_library(tmp_path / "-mes jeux \"SD\" é")
    installdir = "-Éric's \"Quest\" 2"
    game = steam.add_game(10, name='The "Quest" é', installdir=installdir, library=library)
    write(os.path.join(game, "-dir with space", "-pak 'é' \"q\".bin"))
    write(os.path.join(game, "--help"))
    before = snapshot(game)

    games = probe_core.list_games(steam.home)
    assert [g["name"] for g in games] == ['The "Quest" é']
    assert probe_core.move_aside(steam.home, 10)["moved"] == 2
    assert os.path.isdir(os.path.join(aside(library, 10), "files"))
    assert probe_core.put_back(steam.home, 10)["restored"] == 2
    assert snapshot(game) == before


# --- conflicts ---

def test_put_back_never_overwrites_and_continues_with_the_others(steam):
    game = standard_game(steam)
    probe_core.move_aside(steam.home, 10)
    new = write(os.path.join(game, "game.exe"), size=10, fill=b"N")

    result = probe_core.put_back(steam.home, 10)
    assert result["restored"] == 2
    assert result["complete"] is False
    assert result["conflicts"] == ["game.exe"]
    with open(new, "rb") as f:
        assert f.read() == b"N" * 10
    kept = os.path.join(aside(steam.root, 10), "files", "game.exe")
    assert os.path.getsize(kept) == 2 * MB
    assert os.path.exists(os.path.join(game, "data", "pak0.bin"))


def test_put_back_treats_a_dangling_symlink_as_a_conflict(steam):
    game = steam.add_game(10)
    write(os.path.join(game, "f.bin"))
    probe_core.move_aside(steam.home, 10)
    os.symlink("/nowhere", os.path.join(game, "f.bin"))

    assert probe_core.put_back(steam.home, 10)["conflicts"] == ["f.bin"]
    assert os.readlink(os.path.join(game, "f.bin")) == "/nowhere"


def test_put_back_reports_a_file_where_a_folder_was(steam):
    game = steam.add_game(10)
    write(os.path.join(game, "data", "f.bin"))
    write(os.path.join(game, "other.bin"))
    probe_core.move_aside(steam.home, 10)
    os.rmdir(os.path.join(game, "data"))
    write(os.path.join(game, "data"), size=3)

    result = probe_core.put_back(steam.home, 10)
    assert result["restored"] == 1
    assert result["conflicts"] == [os.path.join("data", "f.bin")]


def test_put_back_does_not_write_through_a_symlinked_folder(steam, tmp_path):
    game = steam.add_game(10)
    write(os.path.join(game, "data", "f.bin"))
    probe_core.move_aside(steam.home, 10)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.rmdir(os.path.join(game, "data"))
    os.symlink(str(elsewhere), os.path.join(game, "data"))

    assert probe_core.put_back(steam.home, 10)["conflicts"] == [os.path.join("data", "f.bin")]
    assert os.listdir(str(elsewhere)) == []


# --- interruption ---

class Killed(BaseException):
    pass


def die_after(monkeypatch, count):
    real = os.rename
    calls = []

    def rename(src, dst):
        if len(calls) == count:
            raise Killed()
        calls.append(src)
        real(src, dst)

    monkeypatch.setattr(os, "rename", rename)


@pytest.mark.parametrize("survived", [0, 1, 2])
def test_interrupted_move_aside_is_recovered_by_put_back(steam, monkeypatch, survived):
    game = standard_game(steam)
    before = snapshot(game)
    with monkeypatch.context() as m:
        die_after(m, survived)
        with pytest.raises(Killed):
            probe_core.move_aside(steam.home, 10)

    result = probe_core.put_back(steam.home, 10)
    assert result["restored"] == survived
    assert result["complete"] is True
    assert snapshot(game) == before


@pytest.mark.parametrize("survived", [0, 1, 2])
def test_interrupted_put_back_is_finished_by_put_back(steam, monkeypatch, survived):
    game = standard_game(steam)
    before = snapshot(game)
    probe_core.move_aside(steam.home, 10)
    with monkeypatch.context() as m:
        die_after(m, survived)
        with pytest.raises(Killed):
            probe_core.put_back(steam.home, 10)

    assert probe_core.put_back(steam.home, 10)["restored"] == 3 - survived
    assert snapshot(game) == before


def test_record_is_on_disk_before_the_first_rename(steam, monkeypatch):
    standard_game(steam)
    real = os.rename
    seen = []

    def rename(src, dst):
        with open(os.path.join(aside(steam.root, 10), "record.json"), encoding="utf-8") as f:
            seen.append(json.load(f)["installdir"])
        real(src, dst)

    monkeypatch.setattr(os, "rename", rename)
    probe_core.move_aside(steam.home, 10)
    assert seen == ["Sample Game"] * 3


@pytest.mark.parametrize("change", ["vanished", "renamed"])
def test_put_back_works_without_the_original_manifest(steam, change):
    game = standard_game(steam)
    before = snapshot(game)
    probe_core.move_aside(steam.home, 10)
    if change == "vanished":
        os.remove(steam.manifest_path(10))
    else:
        steam.add_game(10, installdir="Somewhere Else", state_flags=1026)

    assert probe_core.put_back(steam.home, 10)["restored"] == 3
    assert snapshot(game) == before


def test_put_back_recreates_a_removed_game_folder(steam):
    import shutil
    game = steam.add_game(10)
    write(os.path.join(game, "data", "f.bin"))
    probe_core.move_aside(steam.home, 10)
    shutil.rmtree(game)

    assert probe_core.put_back(steam.home, 10)["complete"] is True
    assert os.path.getsize(os.path.join(game, "data", "f.bin")) == 2 * MB


def test_put_back_with_a_damaged_record_moves_nothing(steam):
    standard_game(steam)
    probe_core.move_aside(steam.home, 10)
    with open(os.path.join(aside(steam.root, 10), "record.json"), "w") as f:
        f.write("{")

    result = probe_core.put_back(steam.home, 10)
    assert result["restored"] == 0 and result["complete"] is False
    assert result["errors"]
    assert os.path.exists(os.path.join(aside(steam.root, 10), "files", "game.exe"))


def test_put_back_with_nothing_moved(steam):
    standard_game(steam)
    result = probe_core.put_back(steam.home, 10)
    assert result["restored"] == 0 and result["complete"] is True


# --- refusals ---

@pytest.mark.parametrize("kwargs,word", [
    ({"state_flags": 1026}, "StateFlags"),
    ({"state_flags": 6}, "StateFlags"),
    ({"last_updated": None}, "LastUpdated"),
    ({"last_updated": 0}, "LastUpdated"),
])
def test_refuses_games_not_safely_installed(steam, kwargs, word):
    game = standard_game(steam, **kwargs)
    before = snapshot(game)
    with pytest.raises(probe_core.ProbeError, match=word):
        probe_core.move_aside(steam.home, 10)
    assert snapshot(game) == before


def test_refuses_a_second_move_before_put_back(steam):
    game = standard_game(steam)
    probe_core.move_aside(steam.home, 10)
    write(os.path.join(game, "game.exe"))
    with pytest.raises(probe_core.ProbeError, match="Put back"):
        probe_core.move_aside(steam.home, 10)
    assert os.path.exists(os.path.join(game, "game.exe"))


def test_can_move_again_after_put_back(steam):
    standard_game(steam)
    for _ in range(2):
        assert probe_core.move_aside(steam.home, 10)["moved"] == 3
        assert probe_core.put_back(steam.home, 10)["restored"] == 3


def test_refuses_an_unknown_game(steam):
    with pytest.raises(probe_core.ProbeError):
        probe_core.move_aside(steam.home, 999)


@pytest.mark.parametrize("installdir", ["..", ".", "", "../..", "a/b", "/etc"])
def test_rejects_installdir_escaping_common(steam, installdir):
    steam.add_game(10, installdir=installdir)
    write(os.path.join(steam.root, "steamapps", "stray.bin"))
    with pytest.raises(probe_core.ProbeError, match="install folder"):
        probe_core.move_aside(steam.home, 10)
    assert os.path.exists(os.path.join(steam.root, "steamapps", "stray.bin"))


def test_rejects_a_symlinked_game_folder(steam, tmp_path):
    big = write(str(tmp_path / "precious" / "big.bin"))
    steam.add_game(10, installdir="x", state_flags=4)
    game = os.path.join(steam.root, "steamapps", "common", "x")
    os.rmdir(game)
    os.symlink(os.path.dirname(big), game)
    with pytest.raises(probe_core.ProbeError, match="install folder"):
        probe_core.move_aside(steam.home, 10)
    assert os.path.exists(big)


def test_a_failed_rename_is_reported_and_the_rest_continue(steam, monkeypatch):
    standard_game(steam)
    real = os.rename

    def rename(src, dst):
        if src.endswith("game.exe"):
            raise OSError(18, "cross-device link")
        real(src, dst)

    monkeypatch.setattr(os, "rename", rename)
    result = probe_core.move_aside(steam.home, 10)
    assert result["moved"] == 2
    assert len(result["errors"]) == 1 and "game.exe" in result["errors"][0]


# --- listing and environment ---

def test_list_games_covers_all_libraries_and_skips_tools(steam, tmp_path):
    library = steam.add_library(tmp_path / "sd")
    steam.add_game(10, name="Internal")
    steam.add_game(11, name="On Card", installdir="On Card", library=library)
    steam.add_game(12, name="Proton Pulse", installdir="Proton Pulse")
    for appid, name, installdir in [
        (1493710, "Proton Experimental", "Proton - Experimental"),
        (2805730, "Proton 9.0 (Beta)", "Proton 9.0 (Beta)"),
        (1826330, "Proton EasyAntiCheat Runtime", "Proton EasyAntiCheat Runtime"),
        (1628350, "Steam Linux Runtime 3.0 (sniper)", "SteamLinuxRuntime_sniper"),
        (228980, "Steamworks Common Redistributables", "Steamworks Shared"),
    ]:
        steam.add_game(appid, name=name, installdir=installdir)

    games = probe_core.list_games(steam.home)
    assert [g["appid"] for g in games] == [10, 11, 12]
    assert games[0] == {"appid": 10, "name": "Internal", "size": 12345, "last_updated": UPDATED,
                        "moved_files": 0, "library": steam.root}


def test_list_games_marks_moved_games_even_without_a_manifest(steam):
    standard_game(steam)
    probe_core.move_aside(steam.home, 10)
    assert probe_core.list_games(steam.home)[0]["moved_files"] == 3

    os.remove(steam.manifest_path(10))
    games = probe_core.list_games(steam.home)
    assert [(g["appid"], g["moved_files"], g["name"]) for g in games] == [(10, 3, "Sample Game")]


def test_list_games_survives_a_missing_library_and_a_bad_manifest(steam, tmp_path):
    library = steam.add_library(tmp_path / "sd")
    import shutil
    shutil.rmtree(library)
    steam.add_game(10)
    with open(steam.manifest_path(11), "w") as f:
        f.write("not a manifest {{{")
    assert [g["appid"] for g in probe_core.list_games(steam.home)] == [10]


def test_environment_reports_tools_and_newer_files(steam):
    standard_game(steam)
    probe_core.move_aside(steam.home, 10)
    game = os.path.join(steam.root, "steamapps", "common", "Sample Game")
    write(os.path.join(game, "new.cfg"), size=5, mtime=UPDATED + 10)

    info = probe_core.environment(steam.home)
    assert set(info["tools"]) == {"zstd", "lz4", "xz", "python3"}
    assert "steamos" in info
    [report] = info["games"]
    assert report["appid"] == 10
    assert report["last_updated_at_move"] == UPDATED
    assert report["last_updated_now"] == UPDATED
    assert report["state_flags_now"] == 4
    assert report["moved_files"] == 3
    assert sorted((f["path"], f["where"]) for f in report["newer_than_last_updated"]) == [
        ("new.cfg", "kept"), (os.path.join("saves", "slot1.sav"), "kept")]
    json.dumps(info)


def test_environment_can_inspect_a_game_that_was_never_moved(steam):
    standard_game(steam)
    assert probe_core.environment(steam.home)["games"] == []
    [report] = probe_core.environment(steam.home, 10)["games"]
    assert report["last_updated_at_move"] is None
    assert [f["path"] for f in report["newer_than_last_updated"]] == [os.path.join("saves", "slot1.sav")]
    assert not os.path.exists(os.path.join(steam.root, "steamapps", ".shrinkray-probe"))


def test_environment_follows_a_game_moved_to_another_library_after_put_back(steam, tmp_path):
    library = steam.add_library(tmp_path / "sd")
    standard_game(steam)
    probe_core.move_aside(steam.home, 10)
    probe_core.put_back(steam.home, 10)
    os.remove(steam.manifest_path(10))
    game = steam.add_game(10, library=library)
    write(os.path.join(game, "card.sav"), mtime=UPDATED + 10)

    [report] = probe_core.environment(steam.home)["games"]
    assert report["library"] == library
    assert [f["path"] for f in report["newer_than_last_updated"]] == ["card.sav"]


# --- report contents: moved and eligible files ---

def paths(files):
    return [f["path"] for f in files]


def test_environment_lists_eligible_files_before_a_move(steam):
    standard_game(steam)
    [report] = probe_core.environment(steam.home, 10)["games"]
    assert report["eligible_count"] == 3
    assert report["moved_list"] == []
    assert sorted(paths(report["eligible_list"])) == sorted(
        ["game.exe", os.path.join("data", "pak0.bin"), os.path.join("data", "deep", "er", "pak1.bin")])
    assert all(f["size"] == 2 * MB and f["mtime"] == UPDATED - 100 for f in report["eligible_list"])


def test_environment_lists_moved_files(steam):
    game = standard_game(steam)
    write(os.path.join(game, "saves", "old.sav"), mtime=UPDATED - 50)
    probe_core.move_aside(steam.home, 10)

    [report] = probe_core.environment(steam.home)["games"]
    assert report["moved_files"] == 4
    assert {"path": os.path.join("saves", "old.sav"), "size": 2 * MB, "mtime": UPDATED - 50} in report["moved_list"]
    assert len(report["moved_list"]) == 4
    assert report["eligible_count"] == 0 and report["eligible_list"] == []


@pytest.mark.parametrize("moved", [False, True])
def test_capped_file_lists_keep_likely_saves_then_the_newest(steam, monkeypatch, moved):
    monkeypatch.setattr(probe_core, "MAX_LISTED", 7)
    game = steam.add_game(10)
    likely = [os.path.join("SaveGames", "a.bin"), "Profile1.bin", "slot_2.bin",
              os.path.join("User", "b.bin"), "c.sav", "d.dat"]
    for name in likely:
        write(os.path.join(game, name), mtime=UPDATED - 1000)
    write(os.path.join(game, "aaa_old.pak"), mtime=UPDATED - 500)
    write(os.path.join(game, "zzz_new.pak"), mtime=UPDATED - 1)
    if moved:
        probe_core.move_aside(steam.home, 10)

    [report] = probe_core.environment(steam.home, 10)["games"]
    kind = "moved" if moved else "eligible"
    assert report["moved_files" if moved else "eligible_count"] == 8
    assert sorted(paths(report[kind + "_list"])) == sorted(likely + ["zzz_new.pak"])


# --- report contents: Steam's own file lists ---

def test_environment_reports_depot_manifests_for_the_chosen_game_only(steam, tmp_path):
    library = steam.add_library(tmp_path / "sd")
    steam.add_game(10, library=library, depots={"11": "1111", "12": "2222"})
    for root, size in ((steam.root, 3), (library, 5)):
        write(os.path.join(root, "depotcache", "11_1111.manifest"), size=size)
    os.remove(os.path.join(steam.root, "depotcache", "11_1111.manifest"))
    write(os.path.join(steam.root, "depotcache", "12_2222.manifest"), size=7)

    [report] = probe_core.environment(steam.home, 10)["games"]
    absent = {"exists": False, "size": None}
    assert report["depots"] == [
        {"depot": "11", "manifest": "1111", "steam_root": absent, "library": {"exists": True, "size": 5}},
        {"depot": "12", "manifest": "2222", "steam_root": {"exists": True, "size": 7}, "library": absent},
    ]
    write(os.path.join(library, "steamapps", "common", "Sample Game", "f.bin"))
    probe_core.move_aside(steam.home, 10)
    assert probe_core.environment(steam.home)["games"][0]["depots"] == []


def test_environment_ignores_odd_depot_values(steam):
    steam.add_game(10, depots={"11": "../../x", "../y": "1"})
    [report] = probe_core.environment(steam.home, 10)["games"]
    assert [(d["depot"], d["manifest"]) for d in report["depots"]] == [("11", None)]
    assert report["depots"][0]["steam_root"] == {"exists": False, "size": None}


# --- record.json ---

def test_record_keeps_readable_names(steam):
    game = steam.add_game(10, name="Éric's Quête", installdir="Quête é")
    write(os.path.join(game, "f.bin"))
    probe_core.move_aside(steam.home, 10)

    with open(os.path.join(aside(steam.root, 10), "record.json"), encoding="utf-8") as f:
        text = f.read()
    assert "Éric's Quête" in text and "Quête é" in text
    assert probe_core.put_back(steam.home, 10)["restored"] == 1


def test_a_name_that_is_not_utf8_survives_the_record(steam):
    game = steam.add_game(10, name="bad")
    write(os.path.join(game, "f.bin"))
    with open(steam.manifest_path(10), "rb") as f:
        data = f.read().replace(b'"bad"', b'"bad\xff"')
    with open(steam.manifest_path(10), "wb") as f:
        f.write(data)

    assert probe_core.move_aside(steam.home, 10)["moved"] == 1
    os.remove(steam.manifest_path(10))
    json.dumps(probe_core.list_games(steam.home), ensure_ascii=False).encode("utf-8")
    assert probe_core.put_back(steam.home, 10)["restored"] == 1

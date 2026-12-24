"""What a game list and a job must also get right: odd places, texts and moments.

test_service.py has the ordinary ways, and the made-up Steam folder.
"""

import json
import logging
import os
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
import shrinkray_library as library_module
import shrinkray_messages as messages
import shrinkray_service as service_module
from shrinkray_library import Found, list_entry, refusal_of
from shrinkray_settings import Settings, notes_of, problem_of
from test_service import (
    FILES,
    GAME,
    GB,
    OTHER,
    PATIENCE,
    after,
    always_look,  # noqa: F401
    card,  # noqa: F401
    deck,  # noqa: F401
    flip,
    packed,  # noqa: F401
    quick,  # noqa: F401
    ready,  # noqa: F401
    stop_at,
    wait_until,
)

from shrinkray_engine.model import (
    BadStore,
    Damaged,
    DriveError,
    Game,
    NewerStore,
    OtherFolder,
    ToolFailed,
    UndoImpossible,
)
from shrinkray_engine.recover import State

BUTTONS = ("Compress", "Decompress", "Continue", "Undo", "Delete", "Forget")
FIELDS = {
    "Compress": "can_compress",
    "Decompress": "can_restore",
    "Continue": "can_resume",
    "Undo": "can_undo",
    "Delete": "can_delete",
    "Forget": "can_forget",
}


def buttons_in(text):
    words = (text or "").replace(".", " ").replace(",", " ").split()
    return {button for button in BUTTONS if button in words}


def assert_buttons_work(entry, text=None):
    text = entry["reason"] if text is None else text
    for button in buttons_in(text):
        assert entry[FIELDS[button]], (button, text, entry)


def leftovers(deck):  # noqa: F811
    return deck.service.list_games()["leftovers"]


def uninstall(deck):  # noqa: F811
    """As Steam does, which leaves what it does not know."""
    deck.app_manifest().unlink()


def remembered(deck):  # noqa: F811
    return json.loads(deck.settings.read_text())["games"]


@pytest.fixture
def two(deck, card):  # noqa: F811
    """Compressed on a card and uninstalled there, then the same inside."""
    assert deck.do("compress", GAME, "fast")["ok"]
    uninstall(deck)
    deck.install()
    assert deck.do("compress", GAME, "fast")["ok"]
    return deck


# Two archives of one game


def test_each_archive_has_its_own_notes(two, card):  # noqa: F811
    assert two.entry()["state"] == "compressed"
    assert [each["library"] for each in leftovers(two)] == [str(card)]
    two.start()
    two.describe(depots=[(481, 2)])
    assert two.entry()["updated"]
    assert two.service.decompress(GAME)["choice"] == "updated"


@pytest.mark.parametrize("library", [None, "card"])
def test_deleting_a_leftover_keeps_the_notes_of_the_other(
    two, card, library  # noqa: F811
):
    library = str(card) if library else None
    assert two.service.delete_archive(GAME, library)["ok"]
    assert leftovers(two) == []
    two.assert_packed()
    two.describe(depots=[(481, 2)])
    assert two.entry()["updated"]


def test_deleting_the_archive_of_the_installed_one(two, card):  # noqa: F811
    two.describe(depots=[(481, 2)])
    assert two.service.delete_archive(GAME, two.entry()["library"])["ok"]
    assert two.state() == "normal"
    assert len(leftovers(two)) == 1


def test_a_remembered_conflict_survives_a_leftover(two, card):  # noqa: F811
    (two.paths[GAME][2] / "a.pak").write_bytes(b"newer")
    assert not two.do("decompress", GAME)["ok"]
    two.start()
    assert two.entry()["problem"] == "conflict"
    assert two.service.delete_archive(GAME, str(card))["ok"]
    assert two.entry()["problem"] == "conflict"


def test_two_leftovers(two, card):  # noqa: F811
    uninstall(two)
    places = {each["library"] for each in leftovers(two)}
    assert places == {str(card), str(two.steam.root)}
    assert two.service.delete_archive(GAME, str(two.steam.root))["ok"]
    assert [each["library"] for each in leftovers(two)] == [str(card)]
    assert len(remembered(two)) == 1
    assert not two.service.delete_archive(GAME, "/elsewhere")["ok"]
    assert not two.service.delete_archive(GAME, 7)["ok"]


def test_two_archives_of_an_installed_game(deck, card):  # noqa: F811
    """Such as with the card of another Deck."""
    deck.do("compress", GAME, "fast")
    aside = card.with_name("away")
    card.rename(aside)
    deck.install()
    deck.do("compress", GAME, "fast")
    assert deck.state() == "compressed"
    aside.rename(card)
    assert deck.state() == "compressed"
    assert len(remembered(deck)) == 2
    for library in (deck.steam.root, card):
        deck.steam.add_game(GAME, library=library, depots=[(481, 2)])
    first = deck.entry()
    assert first["updated"]
    assert deck.do("decompress", GAME, True)["ok"]
    second = deck.entry()
    assert second["updated"] and second["library"] != first["library"]


def test_a_card_that_moved_beside_another_archive(two, card):  # noqa: F811
    moved = card.with_name("moved")
    card.rename(moved)
    two.steam.add_libraries(moved)
    two.steam.add_game(GAME, library=moved, depots=[(481, 1)])
    uninstall(two)
    two.describe(depots=[(481, 2)])
    two.service.list_games()
    places = {notes["library"] for notes in remembered(two)}
    assert places == {os.path.realpath(moved), os.path.realpath(two.steam.root)}
    assert all(notes["depots"] == [[481, 1]] for notes in remembered(two))


def test_a_card_that_was_copied(deck, card):  # noqa: F811
    """Both are the same archive, so what is known is true for both."""
    deck.do("compress", GAME, "fast")
    copy = deck.folder / "copy"
    shutil.copytree(card, copy)
    deck.steam.add_libraries(card, copy)
    for library in (card, copy):
        deck.steam.add_game(GAME, library=library, depots=[(481, 2)])
    assert deck.entry()["updated"]
    written = deck.settings.stat().st_mtime_ns
    assert deck.entry()["updated"]
    assert deck.settings.stat().st_mtime_ns == written
    assert deck.service.delete_archive(GAME)["ok"]
    assert deck.entry()["updated"] and len(remembered(deck)) == 1
    assert deck.do("decompress", GAME, True)["ok"]
    assert remembered(deck) == []


def test_a_conflict_moves_with_its_card_but_not_to_a_copy(deck, card):  # noqa: F811
    deck.do("compress", GAME, "fast")
    (deck.paths[GAME][2] / "a.pak").write_bytes(b"newer")
    assert not deck.do("decompress", GAME)["ok"]
    copy = deck.folder / "copy"
    shutil.copytree(card, copy)
    deck.steam.add_libraries(copy, card)
    entry = deck.entry()
    assert entry["library"] == str(copy) and entry["problem"] is None
    assert not entry["can_delete"]
    shutil.rmtree(copy)
    moved = card.with_name("moved")
    card.rename(moved)
    deck.steam.add_libraries(moved)
    entry = deck.entry()
    assert entry["library"] == str(moved) and entry["problem"] == "conflict"


@pytest.fixture
def damaged(deck, card):  # noqa: F811
    """A restore gave back all it could. A copy, made before, is whole."""
    deck.do("compress", GAME, "fast")
    stop_at(deck, "unpack", 3)
    deck.service.decompress(GAME)
    wait_until(lambda: deck.service.stopped)
    deck.hook = lambda step, count: None
    copy = deck.folder / "copy"
    shutil.copytree(card, copy)
    flip(sorted(deck.store().glob("0*.lz4"))[-1])
    deck.start()
    assert not deck.do("resume", GAME)["ok"]
    entry = deck.entry()
    assert entry["problem"] == "damaged" and entry["can_delete"]
    return deck


@pytest.mark.parametrize("way", ["deleted", "deleted alone", "taken out"])
def test_damage_does_not_move_to_a_copy(damaged, card, way):  # noqa: F811
    """The permission to delete would come with it."""
    copy = damaged.folder / "copy"
    if way == "deleted alone":
        assert damaged.service.delete_archive(GAME, str(card))["ok"]
        shutil.rmtree(card)
        copy.rename(card)  # the card of the copy, at the same place
        copy = card
    else:
        damaged.steam.add_libraries(card, copy)
        assert damaged.entry()["problem"] == "damaged"
        if way == "deleted":
            assert damaged.service.delete_archive(GAME, str(card))["ok"]
        else:
            card.rename(damaged.folder / "out")
    for _ in range(2):  # the first look moves the notes
        entry = damaged.entry()
        assert entry["library"] == str(copy) and entry["state"] == "interrupted"
        assert entry["problem"] is None and not entry["can_delete"]
    assert not damaged.service.delete_archive(GAME)["ok"]
    assert damaged.do("resume", GAME)["ok"]


def test_a_conflict_ends_with_the_archive_that_had_it(deck, card):  # noqa: F811
    deck.do("compress", GAME, "fast")
    (deck.paths[GAME][2] / "a.pak").write_bytes(b"newer")
    assert not deck.do("decompress", GAME)["ok"]
    copy = deck.folder / "copy"
    shutil.copytree(card, copy)
    deck.steam.add_libraries(card, copy)
    assert deck.service.delete_archive(GAME, str(card))["ok"]
    entry = deck.entry()
    assert entry["library"] == str(copy) and entry["problem"] is None
    assert not entry["can_delete"]


def test_deleting_a_copy_keeps_the_problem_of_the_other(deck, card):  # noqa: F811
    deck.do("compress", GAME, "fast")
    copy = deck.folder / "copy"
    shutil.copytree(card, copy)
    (deck.paths[GAME][2] / "a.pak").write_bytes(b"newer")
    assert not deck.do("decompress", GAME)["ok"]
    deck.steam.add_libraries(copy, card)
    deck.steam.add_game(GAME, library=copy, depots=[(481, 2)])
    before = remembered(deck)
    assert deck.service.delete_archive(GAME, str(copy))["ok"]
    assert remembered(deck) == before
    assert deck.entry()["library"] == str(card)
    assert deck.entry()["problem"] == "conflict"


def test_a_damaged_card_at_another_place_is_tried_again(damaged, card):  # noqa: F811
    """It could be a copy. Continue tells whether it is not."""
    moved = card.with_name("moved")
    card.rename(moved)
    damaged.steam.add_libraries(moved)
    entry = damaged.entry()
    assert entry["can_resume"] and not entry["can_delete"]
    assert not damaged.do("resume", GAME)["ok"]
    assert damaged.entry()["can_delete"]


def forget_all_but(deck, library):  # noqa: F811
    """As if the settings had lost the notes about the other archives."""
    assert deck.service.stop(PATIENCE)
    settings = json.loads(deck.settings.read_text())
    place = os.path.realpath(library)
    settings["games"] = [each for each in settings["games"] if each["library"] == place]
    assert len(settings["games"]) == 1
    deck.settings.write_text(json.dumps(settings))
    deck.start()
    return settings["games"][0]


@pytest.mark.parametrize("way", ["updated", "conflict", "damaged"])
def test_an_archive_never_gets_the_notes_of_another(deck, card, way):  # noqa: F811
    """They could allow to delete it."""
    deck.do("compress", GAME, "fast")
    if way == "conflict":
        (deck.paths[GAME][2] / "a.pak").write_bytes(b"newer")
        assert not deck.do("decompress", GAME)["ok"]
    if way == "damaged":
        flip(deck.store() / "00001.lz4")
        assert not deck.do("decompress", GAME)["ok"]
    away = card.with_name("away")
    card.rename(away)
    deck.install()
    assert deck.do("compress", GAME, "fast")["ok"]
    if way == "conflict":
        (deck.paths[GAME][2] / "a.pak").write_bytes(b"newer")
        shutil.copystat(
            away / "steamapps/common/Fake Game/a.pak", deck.paths[GAME][2] / "a.pak"
        )
    if way == "damaged":
        deck.counts.clear()
        stop_at(deck, "unpack", 3)
        deck.service.decompress(GAME)
        wait_until(lambda: deck.service.stopped)
        deck.start()
    notes = forget_all_but(deck, card)
    if way == "updated":
        deck.describe(depots=[(481, 2)])
    entry = deck.entry()
    assert not entry["updated"] and entry["problem"] is None
    assert not entry["can_delete"]
    assert not deck.service.delete_archive(GAME)["ok"]
    assert notes in remembered(deck) and len(remembered(deck)) == 2
    uninstall(deck)
    away.rename(card)
    entry = deck.entry(among="games")
    assert entry["library"] == str(card)
    assert entry["problem"] == (None if way == "updated" else way)


@pytest.mark.parametrize("has_archive", [False, True])
def test_two_cards_in_turn_at_one_place(deck, card, has_archive):  # noqa: F811
    deck.do("compress", GAME, "fast")
    first = card.with_name("first")
    card.rename(first)
    (card / "steamapps").mkdir(parents=True)
    deck.describe(depots=[(481, 1)])
    deck.install(library=card)
    if has_archive:
        assert deck.do("compress", GAME, "fast")["ok"]
    assert not deck.entry()["updated"]
    assert len(remembered(deck)) == 1 + has_archive
    second = card.with_name("second")
    for _ in range(2):
        card.rename(second)
        first.rename(card)
        deck.describe(depots=[(481, 2)])
        assert deck.entry()["updated"] and deck.entry()["state"] == "compressed"
        deck.describe()
        assert not deck.entry()["updated"]
        card.rename(first)
        second.rename(card)
        assert not deck.entry()["updated"]
        assert deck.state() == ("compressed" if has_archive else "normal")
    assert len(remembered(deck)) == 1 + has_archive


def test_a_damaged_manifest_uses_no_notes(packed):  # noqa: F811
    """Nobody can tell whose archive it is."""
    before = remembered(packed)
    path = packed.store() / "manifest.json"
    text = path.read_text()
    path.write_text("{")
    packed.describe(depots=[(481, 2)])
    entry = packed.entry()
    assert entry["state"] == "damaged" and not entry["updated"]
    assert remembered(packed) == before
    path.write_text(text)
    assert packed.entry()["updated"]


def test_stopping_just_before_the_compression_leaves_no_notes(
    ready, monkeypatch  # noqa: F811
):
    """There is no archive yet, and nobody would remove them again."""
    after(
        monkeypatch, "check_files", lambda: ready.service.set_running_games([OTHER])
    )
    ready.service.compress(GAME, "fast")
    wait_until(
        lambda: (job := ready.service.list_games()["job"]) and job["step"] == "compress"
    )
    ready.start()
    ready.service.list_games()
    assert not ready.settings.exists() or remembered(ready) == []


def test_notes_that_were_made_for_nothing(ready, monkeypatch):  # noqa: F811
    """Another worker was first, and its archive has another id."""
    real = service_module.pack

    def second(*args, **options):
        real(*args, **{**options, "archive_id": "f" * 32})
        return real(*args, **options)

    monkeypatch.setattr(service_module, "pack", second)
    end = ready.do("compress", GAME, "fast")
    assert not end["ok"] and "already has" in end["message"]
    assert "f" * 32 not in [notes["id"] for notes in remembered(ready)]
    assert remembered(ready) == []
    ready.assert_packed()


def test_a_job_takes_the_notes_of_a_moved_card_along(deck, card):  # noqa: F811
    deck.do("compress", GAME, "fast")
    moved = card.with_name("moved")
    card.rename(moved)
    deck.steam.add_libraries(moved)
    deck.paths[GAME] = ("Fake Game", moved, moved / "steamapps/common/Fake Game")
    (deck.paths[GAME][2] / "a.pak").write_bytes(b"newer")
    assert not deck.do("decompress", GAME)["ok"]
    [notes] = remembered(deck)
    assert notes["library"] == os.path.realpath(moved)
    assert notes["problem"]["kind"] == "conflict" and notes["depots"] == [[481, 1]]


def test_the_install_folder_was_moved_in_steam(deck, card):  # noqa: F811
    deck.do("compress", GAME, "fast")
    name, _, folder = deck.paths[GAME]
    inside = deck.steam.root / "steamapps" / "common" / folder.name
    inside.parent.mkdir(exist_ok=True)
    uninstall(deck)
    folder.rename(inside)
    deck.steam.add_game(GAME, depots=[(481, 1)])
    [entry] = leftovers(deck)
    assert "uninstalled" not in entry["reason"]
    assert "another Steam library" in entry["reason"]
    assert_buttons_work(entry)
    # What the text tells to do works.
    (deck.steam.root / "steamapps" / f"appmanifest_{GAME}.acf").unlink()
    inside.rename(folder)
    deck.describe()
    assert deck.do("decompress", GAME)["ok"]
    deck.assert_whole()


def test_deleting_what_a_moved_game_left_behind(two, card):  # noqa: F811
    answer = two.service.delete_archive(GAME, str(card))
    assert answer["ok"] and "Verify integrity" in answer["message"]


# Games whose drive or files are not there


def restored_and_gone(deck):  # noqa: F811
    """Uninstalled, then restored with restore.sh."""
    uninstall(deck)
    shutil.rmtree(deck.store())


def test_nothing_is_found_where_it_was(packed):  # noqa: F811
    restored_and_gone(packed)
    entry = packed.entry()
    assert entry["state"] == "unavailable" and entry["can_forget"]
    assert "not there" not in entry["reason"]
    assert "another card" in entry["reason"]
    assert packed.service.decompress(GAME)["message"] == entry["reason"]
    assert_buttons_work(entry)
    assert packed.service.forget_game(GAME) == {"ok": True}
    assert packed.entry() is None
    packed.start()
    assert packed.entry() is None


def test_a_drive_that_is_gone_for_good(deck, card):  # noqa: F811
    deck.do("compress", GAME, "fast")
    away = card.with_name("away")
    card.rename(away)
    entry = deck.entry()
    assert "is not there" in entry["reason"] and entry["can_forget"]
    assert_buttons_work(entry)
    assert deck.service.forget_game(GAME)["ok"]
    assert deck.entry() is None
    # Nothing on the drive was touched.
    away.rename(card)
    assert deck.entry()["can_restore"]
    assert deck.do("decompress", GAME)["ok"]
    deck.assert_whole()


def test_old_notes_do_not_hide_a_card_that_is_out(deck, tmp_path):  # noqa: F811
    places = [tmp_path / name for name in ("read", "away", "refused")]
    for place in places:
        (place / "steamapps").mkdir(parents=True)
    deck.steam.add_libraries(*places)
    deck.start()
    for place in places:
        deck.install(library=place)
        assert deck.do("compress", GAME, "fast")["ok"]
        restored_and_gone(deck)
    assert len(remembered(deck)) == 3
    places[1].rename(tmp_path / "out")
    (places[2] / "steamapps").rename(tmp_path / "aside")
    (places[2] / "steamapps").symlink_to("steamapps")  # can't be looked at
    entry = deck.entry()
    assert "can't be read" in entry["reason"] and not entry["can_forget"]
    assert not deck.service.forget_game(GAME)["ok"]
    (places[2] / "steamapps").unlink()
    (tmp_path / "aside").rename(places[2] / "steamapps")
    assert "is not there" in deck.entry()["reason"]
    assert deck.service.forget_game(GAME)["ok"]
    assert "another card" in deck.entry()["reason"]


def test_only_what_is_not_found_can_be_forgotten(two, card):  # noqa: F811
    before = remembered(two)
    entry = two.entry()
    assert entry["can_forget"] is False
    assert leftovers(two)[0]["can_forget"] is False
    assert not two.service.forget_game(GAME)["ok"]
    uninstall(two)
    assert not two.service.forget_game(GAME)["ok"]
    assert not two.service.forget_game(OTHER)["ok"]
    assert not two.service.forget_game("480")["ok"]
    assert remembered(two) == before


def test_forgetting_that_is_not_saved(packed, monkeypatch):  # noqa: F811
    restored_and_gone(packed)

    def full(*names):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", full)
    assert not packed.service.forget_game(GAME)["ok"]
    assert packed.state() == "unavailable"


def test_a_drive_that_cannot_be_read(packed, monkeypatch):  # noqa: F811
    def refuse(library):
        raise DriveError("bad")

    monkeypatch.setattr(library_module, "scan_library", refuse)
    entry = packed.entry()
    assert entry["state"] == "unavailable"
    assert "can't be read" in entry["reason"] and "is not there" not in entry["reason"]
    assert packed.service.decompress(GAME)["message"] == entry["reason"]
    before = remembered(packed)
    assert not entry["can_forget"]
    answer = packed.service.forget_game(GAME)
    assert not answer["ok"] and "can't be read" in answer["message"]
    assert remembered(packed) == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root may read everything")
def test_a_drive_that_refuses_the_first_look(deck, card):  # noqa: F811
    deck.do("compress", GAME, "fast")
    card.chmod(0)
    try:
        entry = deck.entry()
        assert "can't be read" in entry["reason"] and not entry["can_forget"]
        assert not deck.service.forget_game(GAME)["ok"]
    finally:
        card.chmod(0o755)
    assert deck.state() == "compressed"


def test_a_store_that_cannot_be_read(packed, monkeypatch):  # noqa: F811
    def refuse(path):
        raise DriveError("bad")

    monkeypatch.setattr(library_module, "inspect", refuse)
    entry = packed.entry()
    assert entry["state"] == "unavailable" and not entry["can_forget"]
    assert "can't be read" in entry["reason"]
    assert not packed.service.forget_game(GAME)["ok"]


# The buttons that a text names


PROBLEMS = {
    None: None,
    "stopped": {"kind": "stopped", "message": "It stopped."},
    "conflict": {"kind": "conflict", "message": "Files are in the way."},
    "damaged": {"kind": "damaged", "message": "A part is bad.", "again": True},
    "damaged parts": {"kind": "damaged", "message": "Parts are bad."},
    "unreadable": {"kind": "unreadable", "message": "A part is bad."},
}


@pytest.mark.parametrize("problem", PROBLEMS)
@pytest.mark.parametrize("depot", [1, 2])
@pytest.mark.parametrize("flags", [4, 6, 4 | 0x100])
@pytest.mark.parametrize(
    "state",
    [*State, BadStore("x"), NewerStore("x"), OtherFolder(GAME, "Old", "New")],
    ids=str,
)
def test_texts_only_name_buttons_that_work(tmp_path, state, flags, depot, problem):
    game = Game(
        GAME, "G", tmp_path, tmp_path / "G", 0, 0, flags, ((481, depot),)
    )
    trouble = state if isinstance(state, BadStore) else None
    state = None if trouble else state
    problem = PROBLEMS[problem] and {"files": {}, "again": False, **PROBLEMS[problem]}
    notes = notes_of("a" * 32, game, [[481, 1]], problem)
    named = set()
    for more in (
        {},
        {"shares_with": "H"},
        {"is_leftover": True},
        {"is_leftover": True, "is_elsewhere": True},
        {"is_readable": False},
    ):
        if state is State.NONE and more.get("is_leftover"):
            continue  # there is no such thing
        found = Found(game, state, notes, trouble=trouble, problem=problem, **more)
        for is_running in (False, True):
            entry = list_entry(found, is_running, None)
            assert_buttons_work(entry)
            named |= buttons_in(entry["reason"])
            for call in ("compress", "decompress", "resume", "undo", "delete"):
                text = refusal_of(call, found, is_running)
                assert_buttons_work(entry, text or "")
            if entry["can_restore"] and found.updated:
                assert_buttons_work(entry, messages.updated("G", state))
    if state in (State.PACKING, State.RESTORING) and flags == 4:
        assert named & {"Continue", "Undo"}


def test_the_texts_of_every_state_that_is_away():
    assert buttons_in(messages.unreadable("G")) == set()
    for text in (messages.away("G"), messages.not_found("G")):
        assert buttons_in(text) == {"Forget"}


def test_a_conflict_in_an_interrupted_restore(packed):  # noqa: F811
    stop_at(packed, "unpack", 3)
    packed.service.decompress(GAME)
    wait_until(lambda: packed.service.stopped)
    packed.start()
    packed.hook = lambda step, count: None
    missing = [path for path in FILES if not (packed.paths[GAME][2] / path).exists()]
    (packed.paths[GAME][2] / missing[0]).write_bytes(b"newer")
    end = packed.do("resume", GAME)
    entry = packed.entry()
    assert not end["ok"] and "Continue" in end["message"]
    assert "Decompress" not in end["message"]
    assert end["message"] == entry["reason"] and entry["problem"] == "conflict"
    assert_buttons_work(entry)


def test_after_an_update_a_compression_cannot_go_on(ready, always_look):  # noqa: F811
    def hook(step, count):
        if (step, count) == ("pack", 4):
            ready.describe(depots=[(481, 2)])

    ready.hook = hook
    end = ready.do("compress", GAME, "fast")
    entry = ready.entry()
    assert not end["ok"] and not entry["can_resume"]
    assert "Undo" in end["message"] and "Continue" not in end["message"]
    assert_buttons_work(entry, end["message"])
    assert_buttons_work(entry)
    answer = ready.service.resume(GAME)
    assert "Undo" in answer["message"]
    assert_buttons_work(entry, answer["message"])


def test_after_a_halt_nothing_is_offered_that_steam_forbids(
    ready, always_look  # noqa: F811
):
    ready.hook = lambda step, count: (
        ready.describe(StateFlags=4 | 0x100) if (step, count) == ("pack", 4) else 0
    )
    end = ready.do("compress", GAME, "fast")
    assert buttons_in(end["message"]) == set()
    assert buttons_in(ready.entry()["reason"]) == set()
    ready.describe()
    assert {"Continue", "Undo"} <= buttons_in(ready.entry()["reason"])


# Cancelling


def test_cancelling_a_restore_while_an_update_waits(
    packed, always_look  # noqa: F811
):
    packed.describe(StateFlags=6)
    packed.hook = lambda step, count: (
        packed.service.cancel(GAME) if (step, count) == ("unpack", 4) else None
    )
    end = packed.do("decompress", GAME)
    assert end["ok"] and "still compressed" in end["message"], end
    packed.assert_packed()


@pytest.mark.parametrize("change", [{"StateFlags": 6 | 0x100}, {"depots": [(481, 2)]}])
def test_cancelling_a_restore_while_an_update_begins(
    packed, always_look, change  # noqa: F811
):
    packed.describe(StateFlags=6)

    def hook(step, count):
        if (step, count) == ("unpack", 4):
            packed.service.cancel(GAME)
            packed.describe(**{"StateFlags": 6, **change})

    packed.hook = hook
    end = packed.do("decompress", GAME)
    assert not end["ok"] and "Steam began to change" in end["message"]
    assert "undo" not in packed.steps


def test_a_compression_stops_for_an_update_that_waits(
    ready, always_look  # noqa: F811
):
    ready.hook = lambda step, count: (
        ready.describe(StateFlags=6) if (step, count) == ("pack", 4) else None
    )
    end = ready.do("compress", GAME, "fast")
    assert not end["ok"] and "waiting" in end["message"]
    assert "began" not in end["message"]
    assert_buttons_work(ready.entry())
    assert "Undo" in ready.entry()["reason"]


def keep_a_file(deck, monkeypatch, *names):  # noqa: F811
    """As if a file was changed, and its original could not be given back."""
    for name in names:
        real = getattr(service_module, name)

        def work(*args, _real=real, **options):
            args[-1]("a.pak")
            return _real(*args, **options)

        monkeypatch.setattr(service_module, name, work)


def test_a_late_cancel_does_not_hide_what_was_kept(
    packed, monkeypatch  # noqa: F811
):
    after(monkeypatch, "unpack", lambda: packed.service.cancel(GAME))
    keep_a_file(packed, monkeypatch, "unpack")
    end = packed.do("decompress", GAME)
    assert end["ok"] and "too late" in end["message"]
    assert "a.pak" in end["message"] and "Verify integrity" in end["message"]


def test_a_cancelled_compression_tells_what_was_kept(
    ready, monkeypatch  # noqa: F811
):
    keep_a_file(ready, monkeypatch, "undo")
    ready.hook = lambda step, count: (
        ready.service.cancel(GAME) if (step, count) == ("pack", 6) else None
    )
    end = ready.do("compress", GAME, "fast")
    assert end["ok"] and "Cancelled" in end["message"]
    assert "a.pak" in end["message"] and "as it was before" not in end["message"]


def test_cancelling_a_job_that_steam_has_halted(ready, always_look):  # noqa: F811
    answers = []

    real = ready.service._must_end

    def must_end(job):
        if job.halted and not answers:
            answers.append(ready.service.cancel(GAME))
        return real(job)

    ready.hook = lambda step, count: (
        ready.describe(StateFlags=4 | 0x100) if (step, count) == ("pack", 4) else 0
    )
    ready.service._must_end = must_end
    end = ready.do("compress", GAME, "fast")
    assert not end["ok"]
    assert not answers[0]["ok"] and "Steam" in answers[0]["message"]


# Archives that are fine, but not for this game as it is now


def move_into(source, target):
    """Move everything, as a file manager does it, into folders that exist."""
    for path in sorted(source.rglob("*")):
        if path.is_file():
            place = target / path.relative_to(source)
            assert not place.exists()
            place.parent.mkdir(parents=True, exist_ok=True)
            path.rename(place)
    shutil.rmtree(source)


@pytest.mark.parametrize("script_first", [False, True])
@pytest.mark.parametrize("state", ["compressed", "compress", "restore"])
def test_the_install_folder_has_another_name(
    ready, state, script_first  # noqa: F811
):
    """What Steam does when the makers of a game rename its folder."""
    if state == "compress":
        stop_at(ready, "pack", 7)
        ready.service.compress(GAME, "fast")
    else:
        assert ready.do("compress", GAME, "fast")["ok"]
    if state == "restore":
        stop_at(ready, "unpack", 3)
        ready.service.decompress(GAME)
    if state != "compressed":
        wait_until(lambda: ready.service.stopped)
        ready.start()
        assert ready.entry()["unfinished"] == state
    old = ready.paths[GAME][2]
    new = old.with_name("New Name")
    there = {path for path in FILES if (old / path).exists()}
    assert bool(there) == (state != "compressed") and there != set(FILES)
    old.rename(new)
    ready.describe(installdir="New Name")
    entry = ready.entry()
    reason = entry["reason"]
    assert entry["state"] == "blocked"
    assert "damaged" not in reason
    assert not any(entry[field] for field in FIELDS.values())
    for call in ("decompress", "compress", "resume", "undo", "delete_archive"):
        more = ("fast",) if call == "compress" else ()
        answer = getattr(ready.service, call)(GAME, *more)
        assert answer == {"ok": False, "message": reason}

    # What the text tells to do works, in the order it tells.
    script = Path(entry["library"], "steamapps/.shrinkray/480/restore-kit/restore.sh")

    def start_script():
        return subprocess.run(
            ["bash", script], stdin=subprocess.DEVNULL, capture_output=True, timeout=60
        )

    steps = (
        "from the folder New Name into",
        "is named Fake Game",
        "restore.sh",
        "back into New Name",
    )
    places = [reason.index(step) for step in steps]
    assert places == sorted(places)
    assert "steamapps/.shrinkray/480/restore-kit" in reason
    if script_first:  # somebody who did not read to the end
        assert (start_script().returncode == 0) == (state == "compressed")
        assert ready.state() == ("normal" if state == "compressed" else "blocked")
    move_into(new, old)
    if ready.store().exists():
        done = start_script()
        assert done.returncode == 0, done.stdout
    move_into(old, new)
    ready.paths[GAME] = ("Fake Game", ready.steam.root, new)
    ready.assert_whole()
    assert ready.state() == "normal"


def test_a_folder_name_that_comes_back(packed):  # noqa: F811
    packed.describe(installdir="New Name")
    assert packed.state() == "blocked"
    packed.describe()
    assert packed.do("decompress", GAME)["ok"]


def test_a_folder_that_is_renamed_as_a_job_begins(packed, monkeypatch):  # noqa: F811
    real = packed.service._begin

    def begin(job):
        found = real(job)
        manifest = packed.store() / "manifest.json"
        text = manifest.read_text().replace("Fake Game", "Old Name")
        manifest.write_text(text)
        return found

    monkeypatch.setattr(packed.service, "_begin", begin)
    end = packed.do("decompress", GAME)
    assert not end["ok"] and "damaged" not in end["message"]
    entry = packed.entry()
    assert entry["state"] == "blocked" and not entry["can_delete"]


@pytest.mark.parametrize("is_leftover", [False, True])
def test_an_archive_of_a_newer_version(packed, is_leftover):  # noqa: F811
    path = packed.store() / "manifest.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "version": 2}))
    # Its journal may have changed as well.
    (packed.store() / "journal.jsonl").write_text('{"new": 1}\n')
    if is_leftover:
        uninstall(packed)
        [entry] = leftovers(packed)
    else:
        entry = packed.entry()
        assert entry["state"] == "blocked"
    assert "Update ShrinkRay" in entry["reason"] and "damaged" not in entry["reason"]
    assert not entry["can_delete"]
    answer = packed.service.delete_archive(GAME)
    assert not answer["ok"] and "Update ShrinkRay" in answer["message"]
    assert path.exists()


def test_a_store_that_was_copied_from_another_game(packed):  # noqa: F811
    packed.install(OTHER, "Other Game")
    shutil.copytree(packed.store(), packed.store(OTHER))
    entry = packed.entry(OTHER)
    assert entry["state"] == "damaged" and entry["can_delete"]
    assert not packed.service.decompress(OTHER)["ok"]
    # What is known is about the other game.
    before = remembered(packed)
    packed.describe(OTHER, depots=[(501, 2)])
    assert not packed.entry(OTHER)["updated"]
    assert packed.service.delete_archive(OTHER)["ok"]
    assert remembered(packed) == before


# What may be deleted


def test_a_conflict_that_was_solved_by_hand(packed):  # noqa: F811
    """With the other files away, the archive is the only copy."""
    target = packed.paths[GAME][2] / "a.pak"
    target.write_bytes(b"newer")
    packed.do("decompress", GAME)
    assert packed.entry()["can_delete"]
    target.rename(packed.folder / "aside")
    entry = packed.entry()
    assert not entry["can_delete"] and entry["problem"] is None
    assert entry["can_restore"] and entry["reason"] is None
    assert not packed.service.delete_archive(GAME)["ok"]
    (packed.folder / "aside").rename(target)
    assert packed.entry()["can_delete"]
    target.write_bytes(FILES["a.pak"])
    assert not packed.entry()["can_delete"]
    assert packed.do("decompress", GAME)["ok"]
    packed.assert_whole()


def test_a_conflict_with_a_link(packed):  # noqa: F811
    folder = packed.paths[GAME][2]
    (folder / "data").rmdir()
    (folder / "data").symlink_to(packed.folder)
    assert not packed.do("decompress", GAME)["ok"]
    entry = packed.entry()
    assert entry["problem"] == "conflict" and entry["can_delete"]
    (folder / "data").unlink()
    assert not packed.entry()["can_delete"]


def test_a_bad_part_does_not_allow_to_delete_the_good_ones(ready):  # noqa: F811
    """Found while compressing, when the others are still the only copy."""
    stop_at(ready, "pack", 7)
    ready.service.compress(GAME, "fast")
    wait_until(lambda: ready.service.stopped)
    ready.start()
    ready.hook = lambda step, count: None
    gone = [path for path in FILES if not (ready.paths[GAME][2] / path).exists()]
    assert gone
    for chunk in ready.store().glob("0*.lz4"):
        chunk.write_bytes(b"")
    end = ready.do("resume", GAME)
    entry = ready.entry()
    assert not end["ok"] and "can't be read" in end["message"]
    assert entry["state"] == "interrupted" and not entry["can_delete"]
    assert buttons_in(entry["reason"]) == {"Undo"}
    assert not ready.do("undo", GAME)["ok"]
    assert ready.entry()["state"] == "damaged" and ready.entry()["can_delete"]


def test_a_tool_that_was_killed_proves_no_damage(packed, monkeypatch):  # noqa: F811
    real = service_module.unpack

    def killed(*args):
        real(*args[:3], lambda: packed.counts.get("unpack", 0) > 3, *args[4:])
        raise Damaged("0", ["0"], ["a.pak"]) from ToolFailed("x", -9)

    monkeypatch.setattr(service_module, "unpack", killed)
    end = packed.do("decompress", GAME)
    entry = packed.entry()
    assert not end["ok"] and "can't be read" in end["message"]
    assert entry["state"] == "interrupted" and not entry["can_delete"]
    assert_buttons_work(entry, end["message"])


def test_a_job_cannot_begin_while_an_archive_is_deleted(
    packed, monkeypatch  # noqa: F811
):
    packed.describe(depots=[(481, 2)])
    real = service_module.discard_archive
    answers = []

    def discard(game):
        answers.append(packed.service.decompress(GAME, True))
        answers.append(packed.service.delete_archive(GAME))
        answers.append(packed.service.get_estimates(GAME))
        real(game)

    monkeypatch.setattr(service_module, "discard_archive", discard)
    assert packed.service.delete_archive(GAME)["ok"]
    assert [answer["ok"] for answer in answers] == [False] * 3
    assert all("deleting" in answer["message"] for answer in answers)
    packed.install()  # Steam downloads it again
    assert packed.do("compress", GAME, "fast")["ok"]


def test_a_job_that_is_asked_for_just_before_a_delete(
    packed, monkeypatch  # noqa: F811
):
    """The game was looked at before the deletion began. That is not enough."""
    packed.describe(depots=[(481, 2)])
    real = packed.service._allowed
    deleting, asked = threading.Event(), threading.Event()
    deletion = threading.Thread(target=packed.service.delete_archive, args=(GAME,))

    def discard(game):
        deleting.set()
        assert asked.wait(PATIENCE)

    def allowed(*args):
        found = real(*args)
        deletion.start()
        assert deleting.wait(PATIENCE)
        return found

    monkeypatch.setattr(service_module, "discard_archive", discard)
    monkeypatch.setattr(packed.service, "_allowed", allowed)
    answer = packed.service.decompress(GAME, True)
    asked.set()
    deletion.join(PATIENCE)
    assert not answer["ok"] and "deleting" in answer["message"]
    assert packed.steps == []


def test_a_deletion_that_fails_lets_go_of_the_game(packed, monkeypatch):  # noqa: F811
    packed.describe(depots=[(481, 2)])

    def refuse(game):
        raise DriveError("bad")

    with monkeypatch.context() as patch:
        patch.setattr(service_module, "discard_archive", refuse)
        assert not packed.service.delete_archive(GAME)["ok"]
    assert packed.do("decompress", GAME, True)["ok"]


def test_damage_only_allows_a_deletion_after_a_restore(tmp_path):
    """Before it, the good parts are the only copy of their files."""
    game = Game(GAME, "G", tmp_path, tmp_path / "G", 0, 0, 4)
    problem = problem_of("damaged", "A part is bad.")
    for state in (State.PACKED, State.PACKING, State.RESTORING):
        found = Found(game, state, problem=problem)
        may_be_deleted = refusal_of("delete", found, False) is None
        assert may_be_deleted is (state is State.RESTORING)


# Settings


def test_notes_are_only_changed_by_who_knows_them(tmp_path):
    settings = Settings(tmp_path / "settings.json", logging.getLogger("test"))
    game = Game(GAME, "G", tmp_path / "a", tmp_path, 0, 0)
    here = notes_of("a" * 32, game, [[481, 1]])
    there = {**here, "id": "b" * 32, "depots": None}
    settings.replace(None, here)
    settings.replace(None, there)
    assert settings.games() == [here, there]
    settings.replace({**here, "depots": [[481, 9]]}, None)  # out of date
    settings.replace(None, {**here, "depots": None})
    assert settings.games() == [here, there]
    settings.replace(here, None)
    assert settings.games() == [there]


def test_no_compression_without_notes(ready):  # noqa: F811
    """Or nobody would notice an update later."""
    ready.settings.parent.write_bytes(b"in the way")
    end = ready.do("compress", GAME, "fast")
    assert not end["ok"] and "Nothing was compressed" in end["message"]
    assert "pack" not in ready.steps
    ready.assert_whole()
    ready.settings.parent.unlink()
    assert ready.do("compress", GAME, "fast")["ok"]
    shutil.rmtree(ready.settings.parent)
    ready.settings.parent.write_bytes(b"in the way")
    assert ready.do("decompress", GAME)["ok"]
    ready.assert_whole()


@pytest.mark.parametrize(
    "text",
    [
        "{",
        "[]",
        '{"version": 2, "update_modes": {"480": 1}, "new": 3}',
        '{"version": 1, "games": [{"appid": 480}], "update_modes": {}}',
        '{"version": 1, "games": [], "update_modes": {"480": "x"}}',
    ],
)
def test_settings_that_make_no_sense_are_kept_aside(ready, text):  # noqa: F811
    assert ready.service.stop(PATIENCE)
    folder = ready.settings.parent
    folder.mkdir(exist_ok=True)
    ready.settings.write_text(text)
    ready.start()
    ready.service.list_games()
    assert ready.settings.read_text() == text  # nothing was saved yet
    assert ready.service.save_update_mode(OTHER, 1)["ok"]
    assert (folder / "settings.json.old").read_text() == text
    assert ready.service.save_update_mode(501, 1)["ok"]
    assert (folder / "settings.json.old").read_text() == text
    assert sorted(os.listdir(folder)) == ["settings.json", "settings.json.old"]
    ready.start()
    assert ready.service.get_update_mode(OTHER)["mode"] == 1
    # A second time does not take the place of the first.
    assert ready.service.stop(PATIENCE)
    ready.settings.write_text("again")
    ready.start()
    assert ready.service.save_update_mode(OTHER, 1)["ok"]
    assert (folder / "settings.json.old").read_text() == text
    assert (folder / "settings.json.old-2").read_text() == "again"


def test_good_settings_are_not_kept_aside(packed):  # noqa: F811
    (packed.paths[GAME][2] / "a.pak").write_bytes(b"newer")
    packed.do("decompress", GAME)
    packed.start()
    packed.service.save_update_mode(GAME, 1)
    assert os.listdir(packed.settings.parent) == ["settings.json"]


# What counts as an update


@pytest.mark.parametrize(
    "depots, is_updated",
    [
        ([(481, 1)], False),
        ([(481, 1), (482, 7)], False),  # a DLC
        ([(482, 7), (481, 1)], False),
        ([(481, 2)], True),
        ([(481, 2), (482, 7)], True),
        ([(482, 1)], True),
        ([], True),
    ],
)
def test_a_part_that_was_added_is_no_update(packed, depots, is_updated):  # noqa: F811
    packed.describe(depots=depots)
    assert packed.entry()["updated"] is is_updated
    answer = packed.service.decompress(GAME)
    assert answer["ok"] is not is_updated
    if answer["ok"]:
        assert "ready to play" in packed.outcome()["message"]
        packed.assert_whole()


def test_a_turn_back_that_is_impossible(packed, monkeypatch):  # noqa: F811
    def impossible(*args):
        raise UndoImpossible(["a.pak"])

    monkeypatch.setattr(service_module, "undo", impossible)
    packed.hook = lambda step, count: (
        packed.service.cancel(GAME) if (step, count) == ("unpack", 4) else None
    )
    end = packed.do("decompress", GAME)
    assert not end["ok"] and "a.pak" in end["message"]
    assert "Continue" in end["message"]
    assert_buttons_work(packed.entry(), end["message"])


def test_flipped_bits_and_the_way_out(packed):  # noqa: F811
    for chunk in ("00000.lz4", "00001.lz4"):
        flip(packed.store() / chunk)
    end = packed.do("decompress", GAME)
    entry = packed.entry()
    assert not end["ok"] and entry["reason"] == end["message"]
    assert entry["state"] == "damaged"
    assert buttons_in(end["message"]) == {"Continue", "Delete"}
    assert_buttons_work(entry)
    assert entry["free"] == 99 * GB


@pytest.mark.parametrize("seconds", [0, 7, 7.5])
def test_a_time_is_remembered(tmp_path, seconds):
    assert load_seconds(tmp_path, json.dumps(seconds)) == seconds


@pytest.mark.parametrize(
    "text", ["null", "true", '"7"', "[7]", "-1", "NaN", "Infinity", "1e999", "9" * 400]
)
def test_a_time_that_makes_no_sense(tmp_path, text):
    """The rest of the notes still counts."""
    assert load_seconds(tmp_path, text) is None


def load_seconds(folder, text):
    game = Game(GAME, "G", folder, folder, 0, 0)
    notes = json.dumps(notes_of("a" * 32, game, [[481, 1]], restore_seconds="HERE"))
    path = folder / "settings.json"
    path.write_text('{"games": [%s]}' % notes.replace('"HERE"', text))
    [loaded] = Settings(path, logging.getLogger("test")).games()
    assert loaded["depots"] == [[481, 1]]
    return loaded["restore_seconds"]


def test_notes_from_before_there_were_times(tmp_path):
    game = Game(GAME, "G", tmp_path, tmp_path, 0, 0)
    old = notes_of("a" * 32, game, [[481, 1]])
    del old["restore_seconds"]
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"games": [old], "update_modes": {}}))
    [loaded] = Settings(path, logging.getLogger("test")).games()
    assert loaded == {**old, "restore_seconds": None}


# The interface's log


def logged(deck, caplog, line):  # noqa: F811
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="test"):
        answer = deck.service.add_log(line)
    return answer, [record.getMessage() for record in caplog.records]


@pytest.mark.parametrize(
    "line, text",
    [
        ("Größe 100 % %s {}", "Größe 100 % %s {}"),
        ("a\r\n[ERROR] b", "a  [ERROR] b"),
        ("\x1b[2J\0\t\x85\u2028\u2029|\u202e|\ud800", " [2J     | | "),
        ("x" * 1001, "x" * 1000),
        ("", ""),
    ],
)
def test_a_line_from_the_interface(ready, caplog, line, text):  # noqa: F811
    assert logged(ready, caplog, line) == ({"ok": True}, [f"interface: {text}"])


@pytest.mark.parametrize("line", [None, 7, b"x", ["x"], {"x": "y"}])
def test_only_text_gets_into_the_log(ready, caplog, line):  # noqa: F811
    answer, lines = logged(ready, caplog, line)
    assert not answer["ok"] and answer["message"] and lines == []

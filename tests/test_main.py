"""The Decky wrapper, loaded as Decky does it, with a stand-in for its module."""

import asyncio
import importlib.util
import json
import logging
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest
import shrinkray_library as library_module
import shrinkray_messages as messages
import shrinkray_service as service_module
from fake_steam import FakeSteam, listed
from test_service import FILES, GAME, PATIENCE, quick  # noqa: F401

ROOT = Path(__file__).parent.parent
CALLS = {
    "list_games": (),
    "get_estimates": (999,),
    "cancel_estimates": (),
    "compress": (999, "fast"),
    "decompress": (999,),
    "resume": (999,),
    "undo": (999,),
    "cancel": (999,),
    "delete_archive": (999,),
    "forget_game": (999,),
    "set_running_games": ([],),
    "get_update_mode": (GAME,),
    "save_update_mode": (GAME, 1),
    "clear_update_mode": (GAME,),
    "add_log": ("a line",),
}


@pytest.fixture
def decky(tmp_path, monkeypatch):
    module = types.ModuleType("decky")
    module.DECKY_USER_HOME = str(tmp_path)
    module.DECKY_PLUGIN_SETTINGS_DIR = str(tmp_path / "settings")
    module.DECKY_PLUGIN_DIR = str(tmp_path / "plugin")
    module.logger = logging.getLogger("test")
    module.sent = []

    async def emit(event, *args):
        # Decky sends JSON as UTF-8.
        json.dumps(args, ensure_ascii=False).encode()
        module.sent.append((event, *args, threading.current_thread()))

    module.emit = emit
    monkeypatch.setitem(__import__("sys").modules, "decky", module)
    return module


@pytest.fixture
def steam(tmp_path):
    steam = FakeSteam(tmp_path / ".local" / "share" / "Steam")
    folder = steam.root / "steamapps" / "common" / "Fake Game"
    for path, content in FILES.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_bytes(content)
    steam.add_list([listed(*file) for file in FILES.items()])
    steam.add_game(GAME, depots=[(481, 1)])
    return steam


@pytest.fixture
def main(decky):
    spec = importlib.util.spec_from_file_location("_", ROOT / "main.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def play(main, scenario):
    """Start the plugin, run a scenario and stop it, all on one loop."""

    async def run():
        plugin = main.Plugin()
        await plugin._main()
        try:
            return await asyncio.wait_for(scenario(plugin), PATIENCE)
        finally:
            await plugin._unload()

    return asyncio.run(run())


async def until(is_true):
    while not is_true():
        await asyncio.sleep(0.002)


def named(decky, name):
    return [data for event, data, _ in decky.sent if event == name]


def test_a_whole_round(main, decky, steam):
    async def scenario(plugin):
        assert (await plugin.compress(GAME, "fast")) == {"ok": True}
        await until(lambda: named(decky, "job_finished"))
        (game,) = (await plugin.list_games())["games"]
        assert game["state"] == "compressed"
        assert (await plugin.decompress(GAME)) == {"ok": True}
        await until(lambda: len(named(decky, "job_finished")) == 2)
        assert (await plugin.list_games())["games"][0]["state"] == "normal"

    play(main, scenario)
    assert all(end["ok"] for end in named(decky, "job_finished"))
    assert {event for event, *_ in decky.sent} == {
        "job_progress",
        "job_finished",
        "library_changed",
    }
    # Decky's socket may only be used on its own loop.
    assert {thread for *_, thread in decky.sent} == {threading.current_thread()}
    folder = steam.root / "steamapps" / "common" / "Fake Game"
    assert all((folder / path).read_bytes() == body for path, body in FILES.items())


def test_every_call_gives_an_answer(main, decky, steam):
    async def scenario(plugin):
        for call, args in CALLS.items():
            answer = await getattr(plugin, call)(*args)
            assert answer["ok"] or answer["message"], call
            json.dumps(answer, ensure_ascii=False).encode()
        for call in CALLS:  # too few arguments are no exception either
            assert "ok" in await getattr(plugin, call)()

    play(main, scenario)
    public = {name for name in vars(main.Plugin) if not name.startswith("_")}
    assert public == {*CALLS, "service"}


def test_the_loop_stays_free_while_a_drive_is_slow(main, decky, steam, monkeypatch):
    reading, go_on = threading.Event(), threading.Event()
    real = library_module.scan_library

    def slow(library):
        reading.set()
        assert go_on.wait(PATIENCE)
        return real(library)

    monkeypatch.setattr(library_module, "scan_library", slow)

    async def scenario(plugin):
        asked = [asyncio.create_task(plugin.list_games())]
        asked.append(asyncio.create_task(plugin.compress(GAME, "fast")))
        await until(reading.is_set)
        # These must be answered while the others still wait.
        assert (await plugin.set_running_games([1]))["ok"]
        assert not (await plugin.cancel(GAME))["ok"]
        assert (await plugin.cancel_estimates())["ok"]
        assert not any(task.done() for task in asked)
        go_on.set()
        assert all([(await task)["ok"] for task in asked])

    play(main, scenario)


def test_unloading_during_a_job_is_quick(main, decky, steam):
    async def scenario(plugin):
        await plugin.set_running_games([1])
        await plugin.compress(GAME, "fast")
        await until(lambda: any(e["paused_by"] for e in named(decky, "job_progress")))
        start = time.monotonic()
        await plugin._unload()
        assert plugin.service.stopped
        return time.monotonic() - start

    assert play(main, scenario) < main.STOP_SECONDS + 1
    assert main.STOP_SECONDS < 2


def test_unloading_does_not_wait_for_a_drive_that_hangs(
    main, decky, steam, monkeypatch
):
    go_on = threading.Event()
    hanging = threading.Event()

    def hang(*args):
        hanging.set()
        go_on.wait(PATIENCE)
        return None

    monkeypatch.setattr(main, "STOP_SECONDS", 0.1)
    monkeypatch.setattr(service_module, "check_files", hang)

    async def scenario(plugin):
        await plugin.compress(GAME, "fast")
        await until(hanging.is_set)
        await plugin._unload()
        assert not plugin.service.stopped
        go_on.set()  # an event that comes now finds a closed loop

    play(main, scenario)


def test_events_after_the_loop_has_ended(main, decky):
    loop = asyncio.new_event_loop()
    send = main._sender(loop)
    loop.close()
    with pytest.raises(RuntimeError):  # Events in the service takes care of it
        send("library_changed", {})


def test_a_plugin_that_could_not_start_still_answers(main, decky, monkeypatch):
    def broken(**options):
        raise ZeroDivisionError("a mistake")

    monkeypatch.setattr(main, "Service", broken)

    async def scenario(plugin):
        for call, args in CALLS.items():
            answer = await getattr(plugin, call)(*args)
            assert answer == {"ok": False, "message": messages.UNEXPECTED}

    play(main, scenario)


@pytest.mark.parametrize("is_there", [False, True])
def test_the_folders_of_the_service(main, decky, tmp_path, is_there):
    if is_there:
        (tmp_path / "plugin" / "bin").mkdir(parents=True)

    async def scenario(plugin):
        return plugin.service

    service = play(main, scenario)
    assert service.bin_dir == (tmp_path / "plugin" / "bin" if is_there else None)
    assert service.settings.path == tmp_path / "settings" / "settings.json"
    assert service.steam_root == tmp_path / ".local" / "share" / "Steam"


def test_what_decky_reads_about_the_plugin():
    plugin = json.loads((ROOT / "plugin.json").read_text())
    package = json.loads((ROOT / "package.json").read_text())
    assert plugin["name"] == "ShrinkRay" and plugin["api_version"] == 1
    assert plugin["flags"] == []  # never root
    assert package["name"] == "decky-shrinkray" and package["type"] == "module"
    assert package["version"]


def test_the_service_does_not_know_decky():
    for path in (ROOT / "py_modules").glob("shrinkray_*.py"):
        text = path.read_text()
        assert "import decky" not in text


def test_the_backend_does_without_what_deckys_python_lacks():
    # Decky brings a Python of its own, which doesn't have all modules.
    folder = Path(__file__).parent.parent / "py_modules"
    code = (
        "import sys; sys.modules['shlex'] = None; "
        f"sys.path.insert(0, {str(folder)!r}); "
        "import shrinkray_service, shrinkray_engine.kit"
    )
    subprocess.run([sys.executable, "-c", code], check=True)

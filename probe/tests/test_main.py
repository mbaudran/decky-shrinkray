"""The Decky wrapper, with a stand-in for the `decky` module."""

import asyncio
import importlib
import logging
import os
import sys
import types

import pytest

from conftest import write

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


@pytest.fixture
def plugin(steam, tmp_path, monkeypatch):
    decky = types.ModuleType("decky")
    decky.DECKY_USER_HOME = steam.home
    decky.DECKY_PLUGIN_LOG_DIR = str(tmp_path / "logs")
    decky.logger = logging.getLogger("test")
    monkeypatch.setitem(sys.modules, "decky", decky)
    monkeypatch.delitem(sys.modules, "main", raising=False)
    return importlib.import_module("main").Plugin()


def test_move_put_back_and_report(steam, plugin):
    game = steam.add_game(10)
    write(os.path.join(game, "f.bin"))

    async def scenario():
        await plugin.add_log("GameActionStart app=10")
        assert (await plugin.list_games())[0]["moved_files"] == 0
        assert (await plugin.move_aside(10))["moved"] == 1
        assert (await plugin.put_back(10))["restored"] == 1
        report = await plugin.report(10)
        saved = await plugin.save_report(10)
        return report, saved, await plugin.get_log(2)

    report, saved, tail = asyncio.run(scenario())
    assert "GameActionStart app=10" in report and '"tools"' in report
    assert "move_aside 10" in report
    assert os.path.dirname(saved["path"]) == steam.home
    with open(saved["path"], encoding="utf-8") as f:
        assert "GameActionStart app=10" in f.read()
    assert len(tail) == 2 and "put_back 10" in tail[-1]


def test_refusals_come_back_as_messages(steam, plugin):
    result = asyncio.run(plugin.move_aside(999))
    assert "999" in result["error"]


def test_refusals_say_whether_anything_could_be_aside(steam, plugin):
    game = steam.add_game(10)
    write(os.path.join(game, "f.bin"))

    async def scenario():
        unknown = await plugin.move_aside(999)
        await plugin.move_aside(10)
        return unknown, await plugin.move_aside(10)

    unknown, again = asyncio.run(scenario())
    assert unknown["moved_nothing"] is True
    assert again["error"] and again["moved_nothing"] is False


def test_an_unexpected_failure_does_not_claim_nothing_moved(steam, plugin, monkeypatch):
    import probe_core

    def broken(user_home, appid):
        raise OSError("disk trouble")

    monkeypatch.setattr(probe_core, "move_aside", broken)
    result = asyncio.run(plugin.move_aside(10))
    assert "disk trouble" in result["error"] and "moved_nothing" not in result


def test_report_names_the_moved_files(steam, plugin):
    game = steam.add_game(10)
    write(os.path.join(game, "bigsave.bin"))

    async def scenario():
        await plugin.move_aside(10)
        return await plugin.report(10)

    report = asyncio.run(scenario())
    assert '"moved_list"' in report and "bigsave.bin" in report

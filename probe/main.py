"""Decky wrapper for the probe. The file logic is in py_modules/probe_core.py."""

import asyncio
import json
import os
from datetime import datetime

import decky

import probe_core

REPORT_LOG_LINES = 2000


def _log_path():
    return os.path.join(decky.DECKY_PLUGIN_LOG_DIR, "events.log")


def _append(line):
    try:
        os.makedirs(decky.DECKY_PLUGIN_LOG_DIR, exist_ok=True)
        stamp = datetime.now().astimezone().isoformat(timespec="milliseconds")
        with open(_log_path(), "a", encoding="utf-8", errors="backslashreplace") as f:
            f.write("%s %s\n" % (stamp, line))
    except OSError as error:
        decky.logger.error("Could not write the event log: %s" % error)


def _tail(count):
    try:
        with open(_log_path(), encoding="utf-8", errors="replace") as f:
            return f.read().splitlines()[-count:]
    except OSError:
        return []


def _report(appid):
    facts = {
        "written": datetime.now().astimezone().isoformat(timespec="seconds"),
        "environment": probe_core.environment(decky.DECKY_USER_HOME, appid),
        "games": probe_core.list_games(decky.DECKY_USER_HOME),
    }
    return "ShrinkRay Probe report\n%s\n\nEvent log\n%s\n" % (
        json.dumps(facts, indent=2, ensure_ascii=False), "\n".join(_tail(REPORT_LOG_LINES)))


def _save_report(appid):
    name = "shrinkray-probe-report-%s.txt" % datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    path = os.path.join(decky.DECKY_USER_HOME, name)
    with open(path, "x", encoding="utf-8", errors="backslashreplace") as f:
        f.write(_report(appid))
    return {"path": path}


def _operate(operation, appid):
    try:
        result = operation(decky.DECKY_USER_HOME, appid)
    except probe_core.ProbeError as error:
        result = {"error": str(error)}
        if operation.__name__ == "move_aside":
            # The panel may forget a game it remembered only if this is true.
            result["moved_nothing"] = not isinstance(error, probe_core.AlreadyMoved)
    except Exception as error:
        decky.logger.exception("%s failed" % operation.__name__)
        result = {"error": "%s: %s" % (type(error).__name__, error)}
    _append("%s %s -> %s" % (operation.__name__, appid, json.dumps(result)))
    return result


class Plugin:
    async def _main(self):
        decky.logger.info("ShrinkRay Probe loaded")

    async def _unload(self):
        decky.logger.info("ShrinkRay Probe unloaded")

    def _lock(self):
        # One move at a time, so two button presses cannot work on the same files.
        if not hasattr(self, "lock"):
            self.lock = asyncio.Lock()
        return self.lock

    async def list_games(self):
        return await asyncio.to_thread(probe_core.list_games, decky.DECKY_USER_HOME)

    async def move_aside(self, appid):
        async with self._lock():
            return await asyncio.to_thread(_operate, probe_core.move_aside, appid)

    async def put_back(self, appid):
        async with self._lock():
            return await asyncio.to_thread(_operate, probe_core.put_back, appid)

    async def environment(self, appid=0):
        return await asyncio.to_thread(probe_core.environment, decky.DECKY_USER_HOME, appid)

    async def add_log(self, line):
        await asyncio.to_thread(_append, str(line))

    async def get_log(self, count=20):
        return await asyncio.to_thread(_tail, count)

    async def report(self, appid=0):
        return await asyncio.to_thread(_report, appid)

    async def save_report(self, appid=0):
        return await asyncio.to_thread(_save_report, appid)

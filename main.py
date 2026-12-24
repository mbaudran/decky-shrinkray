"""The Decky plugin: hands the interface's calls to the service.

The calls are in py_modules/shrinkray_service.py. This only knows Decky.

    list_games()
    get_estimates(appid), cancel_estimates()
    compress(appid, method)
    decompress(appid, even_if_updated), resume(...), undo(...)
    cancel(appid)
    delete_archive(appid, library), forget_game(appid)
    set_running_games(appids)
    get_update_mode(appid), save_update_mode(appid, mode), clear_update_mode(appid)
    add_log(line)

Each answer is {"ok": True, ...} or {"ok": False, "message": ...}. The events are
job_progress, job_finished and library_changed, with one dict each.
"""

import asyncio
import time
from pathlib import Path

import decky
from shrinkray_messages import UNEXPECTED
from shrinkray_service import Service

STOP_SECONDS = 1.5  # Decky kills the plugin 5 seconds after it asked it to stop


class Plugin:
    service = None

    async def _main(self):
        # No await before the service is there, so no call can come too early.
        try:
            bundled = Path(decky.DECKY_PLUGIN_DIR) / "bin"
            self.service = Service(
                steam_root=Path(decky.DECKY_USER_HOME) / ".local" / "share" / "Steam",
                settings_file=Path(decky.DECKY_PLUGIN_SETTINGS_DIR) / "settings.json",
                bin_dir=bundled if bundled.is_dir() else None,
                log=decky.logger,
                emit=_sender(asyncio.get_running_loop()),
            )
            self.service.start()
        except Exception:
            decky.logger.exception("ShrinkRay could not start")
            self.service = None

    async def _unload(self):
        """Stop where it is. What was not finished is listed at the next start."""
        if self.service is None:
            return
        self.service.request_stop()
        end = time.monotonic() + STOP_SECONDS
        while not self.service.stopped and time.monotonic() < end:
            await asyncio.sleep(0.02)

    # These only touch memory. On threads they could overtake each other.

    async def cancel(self, appid=None):
        return self._now("cancel", appid)

    async def cancel_estimates(self):
        return self._now("cancel_estimates")

    async def set_running_games(self, appids=None):
        return self._now("set_running_games", appids)

    # These read or write files, so they must not run on Decky's loop.

    async def list_games(self):
        return await self._on_thread("list_games")

    async def get_estimates(self, appid=None):
        return await self._on_thread("get_estimates", appid)

    async def compress(self, appid=None, method=None):
        return await self._on_thread("compress", appid, method)

    async def decompress(self, appid=None, even_if_updated=False):
        return await self._on_thread("decompress", appid, even_if_updated)

    async def resume(self, appid=None, even_if_updated=False):
        return await self._on_thread("resume", appid, even_if_updated)

    async def undo(self, appid=None, even_if_updated=False):
        return await self._on_thread("undo", appid, even_if_updated)

    async def delete_archive(self, appid=None, library=None):
        return await self._on_thread("delete_archive", appid, library)

    async def forget_game(self, appid=None):
        return await self._on_thread("forget_game", appid)

    async def get_update_mode(self, appid=None):
        return await self._on_thread("get_update_mode", appid)

    async def save_update_mode(self, appid=None, mode=None):
        return await self._on_thread("save_update_mode", appid, mode)

    async def clear_update_mode(self, appid=None):
        return await self._on_thread("clear_update_mode", appid)

    async def add_log(self, line=None):
        return await self._on_thread("add_log", line)

    def _now(self, call, *args):
        if self.service is None:
            return {"ok": False, "message": UNEXPECTED}
        return getattr(self.service, call)(*args)

    async def _on_thread(self, call, *args):
        return await asyncio.to_thread(self._now, call, *args)


def _sender(loop):
    """A function that any thread can call to send an event through Decky."""
    tasks = set()  # the loop itself does not keep a task alive

    def done(task):
        tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            decky.logger.warning("an event was not sent: %r", task.exception())

    def send(event, data):
        task = loop.create_task(decky.emit(event, data))
        tasks.add(task)
        task.add_done_callback(done)

    return lambda event, data: loop.call_soon_threadsafe(send, event, data)

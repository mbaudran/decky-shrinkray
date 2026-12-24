"""Sending events to the interface without making a job wait."""

import logging
import threading
import time
from collections import deque
from typing import Callable, Optional

EVENT_GAP = 0.25  # seconds between two job_progress events


def sendable(value):
    """The same with only real text in it.

    The name of a file or game need not be UTF-8, but Decky encodes every answer
    as such. It would never send one that can't be encoded.
    """
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, dict):
        return {key: sendable(each) for key, each in value.items()}
    if isinstance(value, (list, tuple)):
        return [sendable(each) for each in value]
    return value


class Events:
    """Sends events in order, on a thread of its own.

    Of the progress events, only the latest is kept while the one before was sent
    less than gap seconds ago. It is sent as soon as that time is over, so the
    last one always arrives.
    """

    PROGRESS = "job_progress"

    def __init__(
        self, emit: Callable[[str, dict], None], log: logging.Logger, gap: float
    ):
        self.emit = emit
        self.log = log
        self.gap = gap
        self.waiting = deque()
        self.changed = threading.Condition()
        self.next_progress = 0.0
        self.stopping = False
        self.thread = threading.Thread(target=self._run, daemon=True, name="events")

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        with self.changed:
            self.stopping = True
            self.changed.notify_all()

    def progress(self, data: dict) -> None:
        with self.changed:
            if self.waiting and self.waiting[-1][0] == self.PROGRESS:
                self.waiting.pop()
            self._add(self.PROGRESS, data)

    def send(self, name: str, data: dict) -> None:
        with self.changed:
            self._add(name, data)

    def _add(self, name: str, data: dict) -> None:
        self.waiting.append((name, data))
        self.changed.notify_all()

    def _run(self) -> None:
        while (event := self._next()) is not None:
            name, data = event
            try:
                self.emit(name, sendable(data))
            except Exception as error:
                self.log.warning("the event %s was not sent: %r", name, error)

    def _next(self) -> Optional[tuple]:
        with self.changed:
            while not self.stopping:
                left = None
                if self.waiting:
                    if self.waiting[0][0] != self.PROGRESS:
                        return self.waiting.popleft()
                    left = self.next_progress - time.monotonic()
                    if left <= 0:
                        self.next_progress = time.monotonic() + self.gap
                        return self.waiting.popleft()
                self.changed.wait(left)
            return None

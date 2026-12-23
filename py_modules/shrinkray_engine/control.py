"""How a caller follows, pauses and stops a job.

This holds for every job that takes progress and should_stop.

- progress is called on the job's own thread, about every megabyte that is
  read or written, whatever is being done with it. While a compressor is busy
  without taking more input, it is called a few times per second. The number
  of bytes done never goes down, but stands still while something is checked.
- To pause a job, block inside progress for as long as needed. The job keeps
  its lock, so others get Busy. Nothing has a time limit, and nothing is
  thrown away: when progress returns, the job goes on where it was. If it is
  killed while paused, that is like any other kill.
- should_stop is asked before each chunk, and just after progress is told. When
  it returns true, the chunk or file that is not finished is thrown away, and
  the job ends with its "stopped" result. Flushing a file to a slow drive can't
  be interrupted, so that can still take a moment.
"""

from typing import Callable

Progress = Callable[[int, int], None]  # bytes done, bytes in total
ShouldStop = Callable[[], bool]
OnKept = Callable[[str], None]  # the path of a file, relative to the game's folder

ASK_EVERY = 1 << 20


class Stopped(Exception):
    """should_stop returned true. The jobs turn this into their result."""


class StopCheck:
    """Asks should_stop often enough, but not for every small block."""

    def __init__(self, should_stop: ShouldStop):
        self.should_stop = should_stop
        self.unasked = 0  # bytes since it was last asked

    def now(self) -> None:
        self.unasked = 0
        if self.should_stop():
            raise Stopped

    def worked(self, count: int) -> None:
        self.unasked += count
        if self.unasked >= ASK_EVERY:
            self.now()

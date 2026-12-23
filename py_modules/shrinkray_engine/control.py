"""What a job is given to tell its caller things, and to be stopped."""

from typing import Callable

Progress = Callable[[int, int], None]  # bytes done, bytes in total
ShouldStop = Callable[[], bool]
OnKept = Callable[[str], None]  # the path of a file, relative to the game's folder

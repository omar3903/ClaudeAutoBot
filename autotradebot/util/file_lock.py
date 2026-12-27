"""A lock that other programs see: one byte of a file, held through the operating system.

The system lets go of it when the program that holds it ends, however it ends, so no lock is ever left
behind by a crash or a power cut."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import IO, Iterator

try:
    import msvcrt
except ImportError:                                            # not Windows
    msvcrt = None                                              # type: ignore[assignment]
    import fcntl


def take(handle: IO[bytes]) -> bool:
    """Take the lock on an open file, if nobody has it."""
    try:
        if msvcrt is not None:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def let_go(handle: IO[bytes]) -> None:
    if msvcrt is not None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def only_one(path: Path) -> Iterator[bool]:
    """Hold the lock on ``path`` for the length of the block. Yields whether this program got it: False
    means another one has it, and nothing is held."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab") as handle:
        mine = take(handle)
        try:
            yield mine
        finally:
            if mine:
                let_go(handle)


def is_held(path: Path) -> bool:
    """Whether some program holds the lock on ``path`` right now."""
    if not path.exists():
        return False
    with only_one(path) as mine:
        return not mine

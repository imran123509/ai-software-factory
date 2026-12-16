"""Locks that hold across tasks and across worker processes on one machine.

The repositories live on local disk, so an operating-system file lock is the right scope: it
covers every worker that can touch them, and the system releases it if a process dies.
"""

import asyncio
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

_POLL_SECONDS = 0.05

if sys.platform == "win32":
    import msvcrt

    def _try_lock(handle: int) -> bool:
        try:
            msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(handle: int) -> None:
        os.lseek(handle, 0, os.SEEK_SET)
        msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(handle: int) -> bool:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def _unlock(handle: int) -> None:
        fcntl.flock(handle, fcntl.LOCK_UN)


@asynccontextmanager
async def file_lock(path: Path) -> AsyncIterator[None]:
    """Exclusive among all holders of `path`. Not re-entrant: never take it twice in one
    call chain. Waiting polls, so a cancelled waiter leaves nothing behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        # An operating-system lock has no event to await.
        while not _try_lock(handle):  # noqa: ASYNC110
            await asyncio.sleep(_POLL_SECONDS)
        try:
            yield
        finally:
            _unlock(handle)
    finally:
        os.close(handle)

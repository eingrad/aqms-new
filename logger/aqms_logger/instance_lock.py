"""One logger per database.

A second copy of the logger (a console window opened while the AQMS-Logger service runs, or
the service starting while a console copy runs) would write the same SQLite file, poll the
same instruments, and fight the first copy for the same MQTT client ID: the broker drops one
each time the other connects. So the logger takes an OS lock on `<database>.lock` and exits if
another copy holds it.

The OS releases the lock when the process ends, even after a crash or a kill, so there is never
a stale lock to clean up. The file itself stays; deleting it is harmless.
"""
from __future__ import annotations

import os
import time


class AlreadyRunning(RuntimeError):
    """Another logger process holds the lock on this database."""


if os.name == "nt":
    import msvcrt

    def _try_lock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)          # OSError if another process holds it

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # BlockingIOError if another holds it

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class InstanceLock:
    def __init__(self, db_path: str):
        self.db_path = os.path.abspath(db_path)
        self.path = self.db_path + ".lock"
        self._fd: int | None = None

    def acquire(self, wait_seconds: float = 5.0, poll_seconds: float = 0.5) -> None:
        """Take the lock, waiting up to `wait_seconds` for a copy that is just stopping."""
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                _try_lock(fd)
                self._fd = fd
                return
            except OSError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise AlreadyRunning(
                        f"another AQMS logger is already running on {self.db_path} (the "
                        "AQMS-Logger service or a console window): stop it first") from None
                time.sleep(poll_seconds)

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            _unlock(self._fd)
        except OSError:
            pass
        os.close(self._fd)
        self._fd = None

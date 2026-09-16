from __future__ import annotations

import asyncio
import errno
import os
import time
from pathlib import Path
from typing import Self

_LOCK_CONTENTION_ERRNOS = {errno.EACCES, errno.EAGAIN}


def _is_lock_contention(exc: OSError) -> bool:
    return exc.errno in _LOCK_CONTENTION_ERRNOS


class FileLock:
    """Small cross-platform advisory lock; one byte is locked on Windows."""

    def __init__(self, path: Path, timeout: float = 30.0, poll_interval: float = 0.05):
        self.path = path
        self.timeout = timeout
        self.poll_interval = poll_interval
        self._file = None

    def _open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._file = self.path.open("a+b")
        self._file.seek(0, os.SEEK_END)
        if self._file.tell() == 0:
            self._file.write(b"0")
            self._file.flush()

    def _close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None

    def __enter__(self) -> Self:
        self._open()
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self._acquire()
                return self
            except OSError as exc:
                if not _is_lock_contention(exc):
                    self._close()
                    raise
                if time.monotonic() >= deadline:
                    self._close()
                    raise TimeoutError(f"Timed out acquiring lock: {self.path}") from exc
                time.sleep(self.poll_interval)

    async def __aenter__(self) -> Self:
        self._open()
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self._acquire()
                return self
            except OSError as exc:
                if not _is_lock_contention(exc):
                    self._close()
                    raise
                if time.monotonic() >= deadline:
                    self._close()
                    raise TimeoutError(f"Timed out acquiring lock: {self.path}") from exc
                await asyncio.sleep(self.poll_interval)

    def _acquire(self) -> None:
        assert self._file is not None
        self._file.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(self._file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _release(self) -> None:
        assert self._file is not None
        self._file.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._file is not None:
            try:
                self._release()
            finally:
                self._close()

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self.__exit__(exc_type, exc, tb)

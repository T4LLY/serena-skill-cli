import asyncio
import errno
from pathlib import Path

import pytest

from serena_skill_cli.locking import FileLock


@pytest.mark.asyncio
async def test_async_lock_wait_does_not_block_event_loop(tmp_path: Path):
    path = tmp_path / "server.lock"
    holder_ready = asyncio.Event()
    release_holder = asyncio.Event()
    waiter_acquired = asyncio.Event()

    async def holder():
        async with FileLock(path, timeout=1.0, poll_interval=0.01):
            holder_ready.set()
            await release_holder.wait()

    async def waiter():
        await holder_ready.wait()
        async with FileLock(path, timeout=1.0, poll_interval=0.01):
            waiter_acquired.set()

    holder_task = asyncio.create_task(holder())
    waiter_task = asyncio.create_task(waiter())
    await holder_ready.wait()
    await asyncio.sleep(0.05)
    release_holder.set()
    await asyncio.wait_for(waiter_acquired.wait(), timeout=0.5)
    await asyncio.gather(holder_task, waiter_task)


def test_lock_retries_only_lock_contention(tmp_path: Path, monkeypatch):
    lock = FileLock(tmp_path / "retry.lock", timeout=1.0, poll_interval=0.0)
    attempts = 0

    def acquire():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError(errno.EACCES, "locked")

    monkeypatch.setattr(lock, "_acquire", acquire)
    monkeypatch.setattr(lock, "_release", lambda: None)

    with lock:
        pass

    assert attempts == 2
    assert lock._file is None


def test_lock_propagates_non_contention_oserror_immediately(tmp_path: Path, monkeypatch):
    lock = FileLock(tmp_path / "broken.lock", timeout=60.0, poll_interval=0.0)
    attempts = 0

    def acquire():
        nonlocal attempts
        attempts += 1
        raise OSError(errno.EBADF, "bad file descriptor")

    monkeypatch.setattr(lock, "_acquire", acquire)

    with pytest.raises(OSError) as exc_info, lock:
        pass

    assert exc_info.value.errno == errno.EBADF
    assert attempts == 1
    assert lock._file is None

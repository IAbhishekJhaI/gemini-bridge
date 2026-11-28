"""Cross-process file lock (msvcrt on Windows, flock elsewhere)."""
from __future__ import annotations

import errno
import os
import time
from contextlib import contextmanager
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

# errno values that mean "someone else holds the lock"; anything else is a real error
_CONTENTION = {errno.EACCES, errno.EAGAIN, getattr(errno, "EDEADLK", -1), getattr(errno, "EDEADLOCK", -1)}


class LockTimeout(TimeoutError):
    pass


def _try_lock(fh) -> bool:
    try:
        if os.name == "nt":
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as e:
        if e.errno in _CONTENTION:
            return False
        raise


def _unlock(fh) -> None:
    try:
        if os.name == "nt":
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fh, fcntl.LOCK_UN)
    except OSError:
        pass


@contextmanager
def file_lock(path: Path, timeout_s: float = 1800, poll_s: float = 0.25):
    """Yields the time spent waiting, in ms. Raises LockTimeout after timeout_s."""
    path.parent.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    fh = open(path, "a+b")
    held = False
    try:
        while not (held := _try_lock(fh)):
            if time.monotonic() - start > timeout_s:
                raise LockTimeout(f"could not acquire {path.name} within {timeout_s:.0f}s")
            time.sleep(poll_s)
        yield int((time.monotonic() - start) * 1000)
    finally:
        if held:
            _unlock(fh)
        fh.close()

"""
file_lock.py — Kunci antar-proses (Windows & Linux/Mac).

Kuncinya dipegang OS, jadi otomatis lepas kalau proses mati/crash.
Gak ada file kunci basi yang harus dihapus manual.
"""

import time
from contextlib import contextmanager
from pathlib import Path

LOCK_DIR = Path(__file__).resolve().parent / "data"


class LockBusy(Exception):
    """Proses lain lagi megang kunci."""


def _try_lock(f):
    try:
        import msvcrt
    except ImportError:
        import fcntl
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)


def _unlock(f):
    try:
        import msvcrt
    except ImportError:
        import fcntl
        fcntl.flock(f, fcntl.LOCK_UN)
    else:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


@contextmanager
def file_lock(name, timeout=0):
    """Pegang kunci `name`. Nunggu maksimal `timeout` detik, lalu LockBusy."""
    LOCK_DIR.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    with open(LOCK_DIR / f"{name}.lock", "a+") as f:
        while True:
            try:
                _try_lock(f)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise LockBusy(name) from None
                time.sleep(0.5)
        try:
            yield
        finally:
            _unlock(f)

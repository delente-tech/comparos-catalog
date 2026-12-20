"""One run per category at a time. An OS file lock (fcntl), so it is released
automatically if the process dies; no stale lock files to clean up."""
from __future__ import annotations

import fcntl
import logging
import os
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)
LOCK_DIR = Path(__file__).resolve().parent.parent / "data" / "locks"


class AlreadyRunning(RuntimeError):
    pass


class CategoryLock:
    def __init__(self, category: str, lock_dir: Optional[Path] = None):
        self.path = Path(lock_dir or LOCK_DIR) / f"{category}.lock"
        self._fh = None

    def acquire(self) -> "CategoryLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            raise AlreadyRunning(f"another run for this category is in progress ({self.path.name})")
        fh.seek(0); fh.truncate(); fh.write(str(os.getpid())); fh.flush()
        self._fh = fh
        log.debug("lock taken: %s (pid %d)", self.path.name, os.getpid())
        return self

    def release(self) -> None:
        if self._fh:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc):
        self.release()


def is_locked(category: str, lock_dir: Optional[Path] = None) -> bool:
    try:
        CategoryLock(category, lock_dir).acquire().release()
        return False
    except AlreadyRunning:
        return True

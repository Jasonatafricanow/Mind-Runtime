"""Cross-process non-blocking exclusive OS file lock for per-agent storage directories.

Lives strictly in the host layer so in-process ``runtime_admission`` keeps its
lock-file-free contract. Uses only stdlib OS locking primitives
(``fcntl.flock`` on POSIX, ``msvcrt.locking`` on Windows).
"""

from __future__ import annotations

import io
import os
import sys
from pathlib import Path
from types import TracebackType

LOCK_FILENAME = ".host-slot.lock"


class AgentDirectoryLockedError(RuntimeError):
    """Raised when an agent storage directory is already locked by another process."""


class AgentDirectoryLock:
    """Non-blocking exclusive cross-process OS lock on ``<agent_dir>/.host-slot.lock``.

    The lock file itself is intentionally never unlinked on ``close()`` so POSIX
    processes cannot suffer the classic unlink-locked-inode race where a third
    process opens a new inode and bypasses mutual exclusion.
    """

    def __init__(self, agent_dir: Path | str) -> None:
        self._agent_dir = Path(agent_dir)
        self._agent_dir.mkdir(parents=True, exist_ok=True)
        self._lock_path = self._agent_dir / LOCK_FILENAME
        self._file: io.FileIO | None = None

        fh = open(self._lock_path, "a+b", buffering=0)
        try:
            fd = fh.fileno()
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\x00")
            if sys.platform == "win32":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise AgentDirectoryLockedError(
                f"agent storage directory {self._agent_dir} is locked by another process"
            ) from exc
        except BaseException:
            fh.close()
            raise
        self._file = fh

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    def close(self) -> None:
        """Idempotently unlock and close the lock handle without deleting the lock file."""
        fh = self._file
        if fh is None:
            return
        self._file = None
        try:
            fd = fh.fileno()
            if sys.platform == "win32":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            fh.close()

    def __enter__(self) -> AgentDirectoryLock:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

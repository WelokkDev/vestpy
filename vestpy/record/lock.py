"""One recorder per recordings folder."""

from __future__ import annotations

import os
from pathlib import Path


class AlreadyRecording(Exception):
    pass


class RecorderLock:
    """One recorder per drop root: a second one hears the same tabs and records everything twice.

    The lock file holds the recorder's pid. A lock whose pid is no longer running
    (a crash, kill -9) is taken over.
    """

    def __init__(self, root: Path) -> None:
        self.path = root / "drop" / ".tap.lock"

    def __enter__(self) -> RecorderLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        mine = self.path.with_name(f".tap.lock.{os.getpid()}")
        mine.write_text(str(os.getpid()))
        try:
            for _ in range(2):
                try:
                    os.link(mine, self.path)
                    return self
                except FileExistsError:
                    pid = _lock_pid(self.path)
                    if pid is not None and _running(pid):
                        raise AlreadyRecording(
                            f"another recorder (pid {pid}) is already running; stop it first, "
                            f"or delete {self.path} if no recorder is running"
                        ) from None
                    self.path.unlink(missing_ok=True)
            raise AlreadyRecording(f"could not take {self.path}; is another recorder starting?")
        finally:
            mine.unlink(missing_ok=True)

    def __exit__(self, *_exc: object) -> None:
        if _lock_pid(self.path) == os.getpid():
            self.path.unlink(missing_ok=True)


def _lock_pid(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def _running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True

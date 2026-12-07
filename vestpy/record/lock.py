"""One recorder per recordings folder."""

from __future__ import annotations

import ctypes
import functools
import os
import sys
from collections.abc import Callable
from pathlib import Path

SYNCHRONIZE = 0x00100000
WAIT_OBJECT_0 = 0
ERROR_INVALID_PARAMETER = 87  # what OpenProcess says for a pid no process has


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
    if sys.platform == "win32":
        # On Windows, os.kill(pid, 0) sends a Ctrl+C rather than checking the pid.
        return _running_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@functools.cache
def _kernel32() -> tuple[ctypes.CDLL, Callable[[], int]]:
    """kernel32, and how to read the error its last call set."""
    if sys.platform != "win32":
        raise OSError("no kernel32 off Windows")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    return kernel32, ctypes.get_last_error


def _running_windows(pid: int) -> bool:
    """False only when Windows says the process is gone: any other doubt keeps the lock, and
    the refusal says how to clear it."""
    kernel32, last_error = _kernel32()
    handle: int | None = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
    if not handle:
        return last_error() != ERROR_INVALID_PARAMETER
    try:
        # A process can be opened after it ends, while anything still holds a handle to it; its
        # handle is signaled once it has ended.
        return kernel32.WaitForSingleObject(handle, 0) != WAIT_OBJECT_0
    finally:
        kernel32.CloseHandle(handle)

"""A trader's hold on its tab, so that nothing else in vestpy refreshes it: a refresh closes
the account socket, and can land in the middle of the trader's click. It covers the market's
tab, so it still holds when the trader moves to a reopened one.

The hold is a lock on a file in the data folder (`vestpy.paths`), taken by the trader's own
process, so the OS drops it when that process ends. Only processes that use the same data
folder see it.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from vestpy.paths import data_path
from vestpy.trade.rules import Refused

if sys.platform == "win32":
    import msvcrt

    LOCKED_AT = 1 << 20  # past the pid: Windows hides a locked byte from other processes

    def _lock(fd: int) -> bool:
        os.lseek(fd, LOCKED_AT, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
else:
    import fcntl

    def _lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True


def _path(port: int, market: str, root: Path | None) -> Path:
    return (root or data_path()) / "trade" / f".tab-{port}-{market}.lock"


def _who(fd: int) -> str:
    os.lseek(fd, 0, os.SEEK_SET)
    pid = os.read(fd, 32).decode(errors="replace").strip()
    return f"pid {pid}" if pid.isdigit() else "another process"


class TabHold:
    """Held for as long as a trader is connected to the `market` tab of the Chrome on `port`.
    Closing the file ends it."""

    def __init__(self, port: int, market: str, root: Path | None = None) -> None:
        self.path = _path(port, market, root)
        self._fd: int | None = None

    def __enter__(self) -> TabHold:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError as e:
            raise Refused(f"can't hold the tab ({e}), so another vestpy process could refresh it") from None
        if not _lock(fd):
            who = _who(fd)
            os.close(fd)
            raise Refused(f"another trader ({who}) is connected to this tab, and connecting would refresh it")
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, str(os.getpid()).encode())
        self._fd = fd
        return self

    def __exit__(self, *_exc: object) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)


def trader_on(port: int, market: str, root: Path | None = None) -> str | None:
    """Who holds that tab, like "pid 1234", or None. Refused if it can't tell."""
    try:
        fd = os.open(_path(port, market, root), os.O_RDONLY)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise Refused(f"can't tell whether a trader is connected to this tab ({e})") from None
    try:
        return None if _lock(fd) else _who(fd)  # a file nobody has locked is a leftover
    finally:
        os.close(fd)

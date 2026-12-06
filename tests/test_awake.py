"""KeepAwake: no idle sleep while vestpy is connected."""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Any, NoReturn

import pytest

import vestpy.awake as awake_module
from vestpy.awake import NAME, KeepAwake

MAC_ONLY = pytest.mark.skipif(sys.platform != "darwin", reason="IOKit is macOS's")
WINDOWS_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="power requests are Windows'")


def _held_by_this_process() -> bool:
    out = subprocess.run(["pmset", "-g", "assertions"], capture_output=True, text=True, check=True).stdout
    return any(
        f"pid {os.getpid()}(" in line and "PreventUserIdleSystemSleep" in line and NAME in line
        for line in out.splitlines()
    )


@MAC_ONLY
def test_this_process_holds_off_idle_sleep_until_stopped() -> None:
    awake = KeepAwake(lambda _words: None)
    awake.stop()
    assert awake.start() and awake.holding
    try:
        assert _held_by_this_process()
    finally:
        awake.stop()
    awake.stop()
    assert not awake.holding and not _held_by_this_process()


@WINDOWS_ONLY
def test_windows_takes_and_gives_back_a_power_request() -> None:
    notes: list[str] = []
    awake = KeepAwake(notes.append)
    assert awake.start() and awake.holding, notes
    awake.stop()
    awake.stop()
    assert not awake.holding


def test_without_iokit_it_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing() -> NoReturn:
        raise OSError("no IOKit here")

    monkeypatch.setattr(awake_module, "_iokit", missing)
    notes: list[str] = []
    awake = KeepAwake(notes.append, platform="darwin")
    assert not awake.start() and not awake.holding
    assert notes == ["can't keep the computer awake (no IOKit here): if it sleeps, the connection to the page breaks"]


def test_a_refusal_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    class Refusing:
        def CFStringCreateWithCString(self, *_args: object) -> int:
            return 1

        def CFRelease(self, *_args: object) -> None:
            pass

        def IOPMAssertionCreateWithName(self, *_args: object) -> int:
            return 0xE00002C2 - (1 << 32)  # kIOReturnBadArgument, signed as ctypes returns it

    monkeypatch.setattr(awake_module, "_iokit", lambda: (Refusing(), Refusing()))
    notes: list[str] = []
    awake = KeepAwake(notes.append, platform="darwin")
    assert not awake.start() and not awake.holding
    assert notes == ["can't keep the computer awake (macOS refused it: 0xe00002c2): if it sleeps, the connection to the page breaks"]


class Kernel32:
    """Stands in for kernel32's power-request calls, recording each."""

    def __init__(self, sets: bool = True) -> None:
        self.sets = sets
        self.did: list[tuple[object, ...]] = []

    def PowerCreateRequest(self, reason: Any) -> int:
        self.did.append(("create", reason.version, reason.flags, reason.why.simple))
        return 7

    def PowerSetRequest(self, request: int, kind: int) -> int:
        self.did.append(("set", request, kind))
        return int(self.sets)

    def PowerClearRequest(self, request: int, kind: int) -> int:
        self.did.append(("clear", request, kind))
        return 1

    def CloseHandle(self, request: int) -> int:
        self.did.append(("close", request))
        return 1


def test_windows_holds_a_named_system_required_request_until_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    kernel32 = Kernel32()
    monkeypatch.setattr(awake_module, "_kernel32", lambda: (kernel32, lambda: 0))
    awake = KeepAwake(lambda _words: None, platform="win32")
    assert awake.start() and awake.holding
    assert kernel32.did == [("create", 0, 1, NAME), ("set", 7, 1)]
    awake.stop()
    awake.stop()
    assert not awake.holding
    assert kernel32.did[2:] == [("clear", 7, 1), ("close", 7)]


def test_a_windows_refusal_says_why_and_lets_the_request_go(monkeypatch: pytest.MonkeyPatch) -> None:
    kernel32 = Kernel32(sets=False)
    monkeypatch.setattr(awake_module, "_kernel32", lambda: (kernel32, lambda: 5))
    notes: list[str] = []
    awake = KeepAwake(notes.append, platform="win32")
    assert not awake.start() and not awake.holding
    assert kernel32.did[-1] == ("close", 7)
    assert notes == ["can't keep the computer awake (Windows refused it: error 5): if it sleeps, the connection to the page breaks"]


def test_elsewhere_it_says_it_cant() -> None:
    notes: list[str] = []
    awake = KeepAwake(notes.append, platform="linux")
    assert not awake.start() and not awake.holding
    assert notes == ["can't keep the computer awake (vestpy can't on linux): if it sleeps, the connection to the page breaks"]

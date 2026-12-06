"""Keep the computer from idle-sleeping while vestpy is connected: one that sleeps drops the
page's connections.

On macOS it holds the assertion `caffeinate -i` holds; on Windows, a system-required power
request. Either is held from this process, so nothing outside it can end the hold early, and
the OS releases it when the process ends.
"""

from __future__ import annotations

import ctypes
import functools
import sys
from collections.abc import Callable

NAME = "vestpy: connected to Vest"  # as `pmset -g assertions` and `powercfg /requests` show it

UTF8 = 0x08000100  # kCFStringEncodingUTF8
LEVEL_ON = 255  # kIOPMAssertionLevelOn

POWER_REQUEST_CONTEXT_VERSION = 0
POWER_REQUEST_CONTEXT_SIMPLE_STRING = 0x1
POWER_REQUEST_SYSTEM_REQUIRED = 1  # PowerRequestSystemRequired
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


@functools.cache
def _iokit() -> tuple[ctypes.CDLL, ctypes.CDLL]:
    iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
    cf.CFStringCreateWithCString.restype = ctypes.c_void_p
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFRelease.restype = None
    create = iokit.IOPMAssertionCreateWithName
    create.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    create.restype = ctypes.c_int
    iokit.IOPMAssertionRelease.argtypes = [ctypes.c_uint32]
    iokit.IOPMAssertionRelease.restype = ctypes.c_int
    return iokit, cf


def _hold_mac() -> int:
    iokit, cf = _iokit()
    held = ctypes.c_uint32(0)
    kind = cf.CFStringCreateWithCString(None, b"PreventUserIdleSystemSleep", UTF8)
    name = cf.CFStringCreateWithCString(None, NAME.encode(), UTF8)
    try:
        code = iokit.IOPMAssertionCreateWithName(kind, LEVEL_ON, name, ctypes.byref(held))
    finally:
        cf.CFRelease(kind)
        cf.CFRelease(name)
    if code != 0:
        raise OSError(f"macOS refused it: {code & 0xFFFFFFFF:#x}")
    return held.value


def _release_mac(held: int) -> None:
    _iokit()[0].IOPMAssertionRelease(held)


class _Detailed(ctypes.Structure):
    # Never filled in: it is here so the union below is as large as Windows' REASON_CONTEXT.
    _fields_ = [
        ("module", ctypes.c_void_p),
        ("id", ctypes.c_uint32),
        ("count", ctypes.c_uint32),
        ("strings", ctypes.c_void_p),
    ]


class _Why(ctypes.Union):
    _fields_ = [("detailed", _Detailed), ("simple", ctypes.c_wchar_p)]


class _Reason(ctypes.Structure):  # REASON_CONTEXT
    _fields_ = [("version", ctypes.c_uint32), ("flags", ctypes.c_uint32), ("why", _Why)]


@functools.cache
def _kernel32() -> tuple[ctypes.CDLL, Callable[[], int]]:
    """kernel32, and how to read the error its last call set."""
    if sys.platform != "win32":
        raise OSError("no kernel32 off Windows")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.PowerCreateRequest.argtypes = [ctypes.POINTER(_Reason)]
    kernel32.PowerCreateRequest.restype = ctypes.c_void_p
    for request in (kernel32.PowerSetRequest, kernel32.PowerClearRequest):
        request.argtypes = [ctypes.c_void_p, ctypes.c_int]
        request.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    return kernel32, ctypes.get_last_error


def _hold_windows() -> int:
    kernel32, last_error = _kernel32()
    reason = _Reason(POWER_REQUEST_CONTEXT_VERSION, POWER_REQUEST_CONTEXT_SIMPLE_STRING, _Why(simple=NAME))
    request: int | None = kernel32.PowerCreateRequest(reason)
    if request is None or request == INVALID_HANDLE_VALUE:
        raise OSError(f"Windows refused it: error {last_error()}")
    if not kernel32.PowerSetRequest(request, POWER_REQUEST_SYSTEM_REQUIRED):
        code = last_error()
        kernel32.CloseHandle(request)
        raise OSError(f"Windows refused it: error {code}")
    return request


def _release_windows(held: int) -> None:
    kernel32, _ = _kernel32()
    kernel32.PowerClearRequest(held, POWER_REQUEST_SYSTEM_REQUIRED)
    kernel32.CloseHandle(held)


_HOLDS: dict[str, tuple[Callable[[], int], Callable[[int], None]]] = {
    "darwin": (_hold_mac, _release_mac),
    "win32": (_hold_windows, _release_windows),
}


class KeepAwake:
    """Holds off the computer's idle sleep from `start` to `stop`, on macOS or Windows."""

    def __init__(self, note: Callable[[str], None], platform: str = sys.platform) -> None:
        self._note = note
        self._platform = platform
        self._held = 0  # the OS's id for the hold; 0 when none is held

    @property
    def holding(self) -> bool:
        return self._held != 0

    def start(self) -> bool:
        """True if it holds. If not, `note` has said why."""
        if self._platform not in _HOLDS:
            return self._cant(f"vestpy can't on {self._platform}")
        hold, _ = _HOLDS[self._platform]
        try:
            self._held = hold()
        except OSError as e:
            return self._cant(str(e))
        return True

    def stop(self) -> None:
        held, self._held = self._held, 0
        if held:
            _HOLDS[self._platform][1](held)

    def _cant(self, why: str) -> bool:
        self._note(f"can't keep the computer awake ({why}): if it sleeps, the connection to the page breaks")
        return False

"""A minimal Chrome DevTools Protocol client: list and open tabs, attach, read events.

Talks only to Chrome's local debugging port (127.0.0.1). Nothing here contacts Vest.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, cast
from urllib.parse import quote, urlsplit

DEBUG_HOST = "127.0.0.1"
DEBUG_PORT = 9222
ORIGIN = "https://next.vestmarkets.com"
DETACHED = ("Inspector.detached", "Inspector.targetCrashed")
STOPPED = "stopped"
LEFT_VEST = "the tab left Vest"


def on_vest(url: str) -> bool:
    return url == ORIGIN or url.startswith(f"{ORIGIN}/")


@dataclass(frozen=True, slots=True)
class Target:
    id: str
    url: str
    title: str
    ws_url: str


class CdpSession(Protocol):
    def send(self, method: str, params: dict[str, object] | None = None) -> int: ...
    def recv(self) -> dict[str, object] | None: ...
    def close(self) -> None: ...


def still_listed(target: Target) -> bool:
    """Whether Chrome still lists the tab. False when Chrome can't be asked."""
    try:
        port = urlsplit(target.ws_url).port or DEBUG_PORT
        return any(t.id == target.id for t in list_targets(port))
    except Exception:
        return False


def list_targets(port: int = DEBUG_PORT) -> list[Target]:
    with urllib.request.urlopen(f"http://{DEBUG_HOST}:{port}/json/list", timeout=5) as response:
        data: object = json.loads(cast(bytes, response.read()))
    out: list[Target] = []
    for item in cast(list[object], data) if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        t = cast(dict[str, object], item)
        ws = t.get("webSocketDebuggerUrl")
        if t.get("type") == "page" and isinstance(ws, str):
            out.append(Target(str(t.get("id", "")), str(t.get("url", "")), str(t.get("title", "")), ws))
    return out


def open_tab(url: str, port: int = DEBUG_PORT) -> None:
    # Chrome opens a tab from /json/new only on a PUT.
    request = urllib.request.Request(f"http://{DEBUG_HOST}:{port}/json/new?{quote(url, safe=':/')}", method="PUT")
    with urllib.request.urlopen(request, timeout=5):
        pass


class _WsCdpSession:
    def __init__(self, ws: Any, timeout_exc: type[BaseException]) -> None:
        self._ws = ws
        self._timeout_exc = timeout_exc
        self._next_id = 0

    def send(self, method: str, params: dict[str, object] | None = None) -> int:
        self._next_id += 1
        self._ws.send(json.dumps({"id": self._next_id, "method": method, "params": params or {}}))
        return self._next_id

    def recv(self) -> dict[str, object] | None:
        try:
            raw = cast(str, self._ws.recv())
        except self._timeout_exc:
            return None
        parsed: object = json.loads(raw)
        return cast(dict[str, object], parsed) if isinstance(parsed, dict) else None

    def close(self) -> None:
        self._ws.close()


def connect_session(ws_url: str) -> CdpSession:
    import websocket  # type: ignore[import-untyped]

    ws_mod: Any = websocket
    ws = ws_mod.create_connection(ws_url, timeout=10, suppress_origin=True)
    ws.settimeout(0.5)
    return _WsCdpSession(ws, ws_mod.WebSocketTimeoutException)


def reload_tab(target: Target) -> None:
    """Load the tab's page again, which brings back one that crashed. Waits for Chrome to take the command."""
    session = connect_session(target.ws_url)
    try:
        asked, until = session.send("Page.reload"), time.monotonic() + 5
        while time.monotonic() < until:
            message = session.recv()
            if message is not None and message.get("id") == asked:
                return
        raise TimeoutError("Chrome didn't answer the reload")
    finally:
        session.close()


def child(d: dict[str, object], key: str) -> dict[str, object]:
    """The object under `key`, or an empty one."""
    value = d.get(key)
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def params(message: dict[str, object]) -> dict[str, object]:
    return child(message, "params")


def received_text(message: dict[str, object]) -> tuple[str, str] | None:
    """A text frame the page received: its socket's id, and its payload."""
    return _frame_text(message, "Network.webSocketFrameReceived")


def sent_text(message: dict[str, object]) -> tuple[str, str] | None:
    """A text frame the page sent: its socket's id, and its payload."""
    return _frame_text(message, "Network.webSocketFrameSent")


def _frame_text(message: dict[str, object], method: str) -> tuple[str, str] | None:
    if message.get("method") != method:
        return None
    p = params(message)
    response = child(p, "response")
    payload = response.get("payloadData")
    if response.get("opcode") != 1 or not isinstance(payload, str):
        return None
    return str(p.get("requestId", "")), payload


def left_vest(message: dict[str, object]) -> bool:
    """The tab itself, not a frame inside it, went to another site."""
    frame = child(params(message), "frame")
    return (
        message.get("method") == "Page.frameNavigated"
        and "parentId" not in frame
        and not on_vest(str(frame.get("url", "")))
    )


class TabReader(threading.Thread):
    """Reads one Vest tab's events on its own thread, until stopped or the tab closes or leaves Vest."""

    commands: tuple[str, ...] = ("Page.enable", "Network.enable")

    def __init__(self, target: Target, connect: Callable[[str], CdpSession] = connect_session) -> None:
        super().__init__(daemon=True, name=f"vest-tab-{target.id[:8]}")
        self.target = target
        self._connect = connect
        self._stopping = threading.Event()
        self._letting_go: str | None = None
        self.session: CdpSession | None = None  # once attached; send on it from this thread only

    def stop(self) -> None:
        self._stopping.set()

    def let_go(self, why: str) -> None:
        """Drop this link to the tab, from any thread: it ends with `why`."""
        self._letting_go = why

    def attached(self) -> None: ...

    def received(self, message: dict[str, object]) -> None: ...

    def idle(self, session: CdpSession) -> None:
        """Nothing arrived for half a second."""

    def ended(self, why: str) -> None: ...

    def run(self) -> None:
        why = STOPPED
        self._letting_go = None
        try:
            session = self._connect(self.target.ws_url)
        except Exception as e:
            self.ended(f"could not attach: {e}")
            return
        self.session = session
        try:
            for command in self.commands:
                session.send(command)
            self.attached()
            while not self._stopping.is_set():
                if self._letting_go is not None:
                    why = self._letting_go
                    break
                message = session.recv()
                if message is None:
                    self.idle(session)
                elif message.get("method") in DETACHED:
                    why = str(message.get("method"))
                    break
                elif left_vest(message):
                    why = LEFT_VEST
                    break
                else:
                    self.received(message)
        except Exception as e:
            why = f"{type(e).__name__}: {e}"
        finally:
            try:
                session.close()
            except Exception:
                pass
            self.ended(why)

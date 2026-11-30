"""A minimal Chrome DevTools Protocol client: list tabs, attach, read events.

Talks only to Chrome's local debugging port (127.0.0.1). Nothing here
contacts Vest.
"""

from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass
from typing import Any, Protocol, cast

DEBUG_HOST = "127.0.0.1"
DEBUG_PORT = 9222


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

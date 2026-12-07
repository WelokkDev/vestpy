"""Which `<market>@<stream>` channels the page has on, from its own SUBSCRIBE/UNSUBSCRIBE messages.

Messages arriving on a channel never mentioned mean it was subscribed before we attached. An
unsubscribed channel stays off whatever arrives late. A closed socket takes its channels with it,
and so does a reload (`reset`): Chrome never reports the old page's sockets closed.
"""

from __future__ import annotations

import json
from typing import cast


class Channels:
    def __init__(self) -> None:
        self._on: dict[str, set[str]] = {}  # socket -> channels on
        self._off: dict[str, set[str]] = {}  # socket -> channels the page unsubscribed

    def sent(self, socket: str, payload: str) -> bool:
        """True if it turned a channel on or off."""
        try:
            msg: object = json.loads(payload)
        except ValueError:
            return False
        if not isinstance(msg, dict):
            return False
        m = cast(dict[str, object], msg)
        method, names = m.get("method"), m.get("params")
        if method not in ("SUBSCRIBE", "UNSUBSCRIBE") or not isinstance(names, list):
            return False
        on, off = self._on.setdefault(socket, set()), self._off.setdefault(socket, set())
        if method == "UNSUBSCRIBE":
            on, off = off, on
        changed = False
        for name in cast(list[object], names):
            if isinstance(name, str) and "@" in name and name not in on:
                on.add(name)
                off.discard(name)
                changed = True
        return changed

    def received(self, socket: str, channel: str) -> bool:
        """True if that shows the channel on, which nothing had said."""
        if "@" not in channel or channel in self._off.get(socket, ()) or channel in self._on.get(socket, ()):
            return False
        self._on.setdefault(socket, set()).add(channel)
        return True

    def closed(self, socket: str) -> bool:
        on, off = self._on.pop(socket, set()), self._off.pop(socket, set())
        return bool(on or off)

    def reset(self) -> bool:
        """The tab loaded a new page. True if any channel was known."""
        known = any(self._on.values()) or any(self._off.values())
        self._on, self._off = {}, {}
        return known

    def sockets(self, channel: str) -> frozenset[str]:
        """The sockets it is on."""
        return frozenset(socket for socket, names in self._on.items() if channel in names)

    def state(self, channel: str) -> bool | None:
        """On, off (unsubscribed), or None (never seen)."""
        if any(channel in names for names in self._on.values()):
            return True
        if any(channel in names for names in self._off.values()):
            return False
        return None

    def on(self) -> set[str]:
        found: set[str] = set()
        for names in self._on.values():
            found |= names
        return found

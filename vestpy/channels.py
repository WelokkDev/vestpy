"""Which of the page's public channels are on, from what the page itself sends and receives.

The page turns a channel on with SUBSCRIBE and off with UNSUBSCRIBE, each on one socket:
clicking the Trades tab subscribes `<symbol>@trades_batch`, leaving it unsubscribes it, and
changing the chart's interval swaps `<symbol>@kline_<interval>` (seen in the 2026-12-01
captures). Watching those messages says exactly when a channel stops, which silence can't:
a quiet market sends nothing either.

- A channel is on once the page subscribes it, or once its messages arrive on a socket that
  never mentioned it (it was subscribed before we attached).
- A channel the page unsubscribed stays off until subscribed again, whatever arrives late.
- A socket that closes takes its channels with it.
- Anything never seen is unknown: `state` says None.

Only channels named `<market>@<stream>` are tracked; the account's are not.
"""

from __future__ import annotations

import json
from typing import cast


class Channels:
    def __init__(self) -> None:
        self._on: dict[str, set[str]] = {}  # socket -> channels on
        self._off: dict[str, set[str]] = {}  # socket -> channels the page unsubscribed

    def sent(self, socket: str, payload: str) -> bool:
        """A message the page sent. True if it turned a channel on or off."""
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
        """A message arrived on `channel`. True if that shows it on, which nothing had said."""
        if "@" not in channel or channel in self._off.get(socket, ()) or channel in self._on.get(socket, ()):
            return False
        self._on.setdefault(socket, set()).add(channel)
        return True

    def closed(self, socket: str) -> bool:
        """The socket closed. True if it had channels on or off."""
        on, off = self._on.pop(socket, set()), self._off.pop(socket, set())
        return bool(on or off)

    def state(self, channel: str) -> bool | None:
        """On, off (the page unsubscribed it), or None: never seen either way."""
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

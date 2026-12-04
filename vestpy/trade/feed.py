"""One Vest tab's live account state and best bid/ask, read through Chrome's debugging port.

Sends nothing to Vest, apart from refreshing the tab once at the start: that is how
we see the private socket open, so we can tell later if it dies. Anything that can't
be trusted afterwards (socket closed, tab gone, a message that doesn't parse) sets
`broken`, and it stays set.

Each change Vest reports goes to `emit` as an event, on this feed's thread, before
anyone can read the change, so nothing acts on it before the listener hears it.
`on_change` is called after every update, so the trader can look again.

`vitals()` says how the feed is doing without taking its lock, so `Trader.health()`
can answer from any thread, even while the feed holds the lock to hand out an event.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import cast

from vestpy.cdp import CdpSession, TabReader, Target, connect_session, params, received_text
from vestpy.fields import UnexpectedShape
from vestpy.markets import Market
from vestpy.messages import TopOfBook, parse_depth
from vestpy.trade.account import CHANNEL, AccountState, parse_account
from vestpy.trade.events import Event, reported
from vestpy.trade.health import Code, Reason

PRIVATE_PATH = "/ws/private"
QUIET_AFTER_S = 45.0  # the page pings the private socket every 30 s
BOOK_MAX_AGE_S = 2.0
ACCOUNT: frozenset[Code] = frozenset({"feed_broken", "no_account", "account_quiet"})


@dataclass(frozen=True, slots=True)
class Vitals:
    """How the feed is doing. The ages are None until there is something to measure."""

    broken: str | None
    book_age_s: float | None  # since the last bid/ask
    account_quiet_s: float | None  # since the account socket last spoke (or opened)

    def reasons(self) -> list[Reason]:
        """Why the feed can't be trusted right now, worst first; empty when it can."""
        found: list[Reason] = []
        if self.broken is not None:
            found.append(Reason("feed_broken", self.broken))
        if self.account_quiet_s is None:
            found.append(Reason("no_account", "the account socket hasn't opened yet"))
        elif self.account_quiet_s > QUIET_AFTER_S:
            found.append(Reason("account_quiet", f"the account socket has been silent for {self.account_quiet_s:.0f} s"))
        if self.book_age_s is None:
            found.append(Reason("no_book", "no bid/ask yet"))
        elif self.book_age_s > BOOK_MAX_AGE_S:
            found.append(Reason("book_stale", f"the bid/ask is {self.book_age_s:.1f} s old"))
        return found


class LiveFeed(TabReader):
    commands = (*TabReader.commands, "Page.reload")

    def __init__(
        self,
        target: Target,
        market: Market,
        *,
        connect: Callable[[str], CdpSession] = connect_session,
        clock: Callable[[], float] = time.monotonic,
        emit: Callable[[Event], None] = lambda _e: None,
        on_change: Callable[[], None] = lambda: None,
    ) -> None:
        super().__init__(target, connect)
        self._clock = clock
        self._emit = emit
        self._on_change = on_change
        self._market = market
        self._private: str | None = None
        self._private_at: float | None = None  # set when the account socket opens
        self._book_at: float | None = None  # set with the first bid/ask
        self._changed = threading.Condition()
        self.state = AccountState()
        self.book: TopOfBook | None = None
        self.broken: str | None = None

    def vitals(self) -> Vitals:
        """How the feed is doing, read without the lock: each value is one attribute, written whole."""
        broken, book_at, account_at = self.broken, self._book_at, self._private_at
        now = self._clock()
        return Vitals(
            broken=broken,
            book_age_s=None if book_at is None else now - book_at,
            account_quiet_s=None if account_at is None else now - account_at,
        )

    def problem(self) -> str | None:
        """Why the feed can't be trusted right now, or None."""
        found = self.vitals().reasons()
        return found[0].words if found else None

    def account_problem(self) -> str | None:
        """Why the account's messages can't be trusted right now, or None."""
        found = [r for r in self.vitals().reasons() if r.code in ACCOUNT]
        return found[0].words if found else None

    def look[T](self, at: Callable[[], T]) -> T:
        """Read several things without one changing underneath."""
        with self._changed:
            return at()

    def wait_for[T](self, find: Callable[[], T | None], timeout_s: float) -> T | None:
        """What `find` returns once it isn't None, or None at the timeout or if the feed breaks."""
        with self._changed:
            self._changed.wait_for(lambda: self.broken is not None or find() is not None, timeout_s)
            return find()

    def ended(self, why: str) -> None:
        self._break(f"lost the tab ({why})")

    def _break(self, why: str) -> None:
        with self._changed:
            self.broken = self.broken or why
            self._changed.notify_all()
        self._on_change()

    def received(self, message: dict[str, object]) -> None:
        method, p = message.get("method"), params(message)
        if method == "Network.webSocketCreated":
            if str(p.get("url", "")).partition("?")[0].endswith(PRIVATE_PATH):
                self._private_opened(str(p.get("requestId", "")))
        elif method == "Network.webSocketClosed":
            if self._private is not None and p.get("requestId") == self._private:
                self._break("the account socket closed")
        else:
            frame = received_text(message)
            if frame is not None:
                self._frame(*frame)

    def _private_opened(self, socket: str) -> None:
        if self._private is not None:
            self._break("the page reconnected, so messages may have been missed")
        with self._changed:
            self._private, self._private_at = socket, self._clock()
            self._changed.notify_all()

    def _frame(self, socket: str, payload: str) -> None:
        if socket == self._private:
            with self._changed:
                self._private_at = self._clock()
        try:
            parsed: object = json.loads(payload)
        except ValueError:
            return
        if not isinstance(parsed, dict):
            return
        msg = cast(dict[str, object], parsed)
        channel = msg.get("channel")
        try:
            if channel == CHANNEL:
                update = parse_account(msg)
                with self._changed:
                    events = reported(self.state, update)
                    self.state.apply(update)
                    for event in events:
                        self._emit(event)
                    self._changed.notify_all()
                self._on_change()
            elif channel == self._market.book_channel:
                top = parse_depth(self._market.symbol, msg)
                if top is not None:
                    with self._changed:
                        self.book, self._book_at = top, self._clock()
                        self._changed.notify_all()
                    self._on_change()
        except UnexpectedShape as e:
            self._break(f"can't read a {channel} message ({e})")

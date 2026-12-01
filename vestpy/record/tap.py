"""Record Vest prices by listening to your own open Chrome.

Reads the websocket frames the Vest page already receives, through Chrome's
local debugging port. It sends nothing to Vest. The one exception: if the tab
shows no frames 10 s after attaching (Chrome only reports connections opened
while listening), it refreshes that tab once, like pressing Cmd-R.
"""

from __future__ import annotations

import queue
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import NamedTuple, Protocol

from vestpy.cdp import (
    DEBUG_PORT,
    CdpSession,
    TabReader,
    Target,
    connect_session,
    list_targets,
    on_vest,
    received_text,
)
from vestpy.markets import MARKETS, require_known
from vestpy.record.drop import DropWriter, print_summary, summarize
from vestpy.record.lock import RecorderLock
from vestpy.record.router import FrameRouter
from vestpy.session import ET, log, now_ms, sleep_until

RELOAD_AFTER_S = 10.0
DISCOVER_EVERY_S = 10.0
STALE_S = 60.0


class TapEvent(NamedTuple):
    kind: str
    target_id: str
    recv_ms: int
    data: str


class Listener(Protocol):
    def start(self) -> None: ...
    def stop(self) -> None: ...


class TabListener(TabReader):
    def __init__(
        self,
        target: Target,
        out: queue.Queue[TapEvent],
        *,
        connect: Callable[[str], CdpSession] = connect_session,
        clock: Callable[[], float] = time.time,
        reload_after_s: float = RELOAD_AFTER_S,
    ) -> None:
        super().__init__(target, connect)
        self._out = out
        self._clock = clock
        self._reload_after_s = reload_after_s
        self._reload_at: float | None = None

    def _emit(self, kind: str, data: str = "") -> None:
        self._out.put(TapEvent(kind, self.target.id, now_ms(), data))

    def attached(self) -> None:
        self._emit("attached", self.target.url.partition("?")[0])
        self._reload_at = self._clock() + self._reload_after_s

    def idle(self, session: CdpSession) -> None:
        if self._reload_at is not None and self._clock() >= self._reload_at:
            self._reload_at = None
            session.send("Page.reload")
            self._emit("reloaded", "no frames since attaching; refreshed the Vest tab once")

    def received(self, message: dict[str, object]) -> None:
        frame = received_text(message)
        if frame is not None:
            self._reload_at = None
            self._emit("frame", frame[1])
        elif message.get("method") == "Network.webSocketClosed":
            self._emit("socket_closed")

    def ended(self, why: str) -> None:
        self._emit("detached", why)


@dataclass
class _Covering:
    opened_ms: int
    last_data: float
    last_ms: int
    tabs: set[str] = field(default_factory=lambda: set[str]())


ListenerFactory = Callable[[Target, "queue.Queue[TapEvent]"], Listener]


class Tap:
    """Listens to every Vest tab and keeps coverage per symbol.

    A symbol is covered while some tab delivers its finest-step book (the
    bid/ask record is live). Coverage closes when the last such tab detaches,
    after 60 s without that book, or when the run ends, and is stamped at the
    last such book message received, never at the moment the silence was noticed.
    """

    def __init__(
        self,
        drop: DropWriter,
        symbols: list[str],
        *,
        until_s: float,
        port: int = DEBUG_PORT,
        targets: Callable[[int], list[Target]] = list_targets,
        listener: ListenerFactory = TabListener,
        clock: Callable[[], float] = time.time,
        log: Callable[[str], None] = print,
    ) -> None:
        self._drop = drop
        self._symbols = symbols
        self._until = until_s
        self._port = port
        self._targets = targets
        self._listener = listener
        self._clock = clock
        self._log = log
        self.router = FrameRouter(drop, set(symbols), log, on_data=self._receiving)
        self._queue: queue.Queue[TapEvent] = queue.Queue()
        self._listeners: dict[str, Listener] = {}
        self._covering: dict[str, _Covering] = {}
        self._ever_covered: set[str] = set()
        self._current_tab = ""
        self._started = clock()
        self._warned: set[str] = set()
        self.coverage: list[tuple[str, int, int, str]] = []

    def run(self) -> str:
        """Record until the deadline or Ctrl-C; says which."""
        last_discover = float("-inf")
        reason = "error"
        try:
            while self._clock() < self._until:
                now = self._clock()
                if now - last_discover >= DISCOVER_EVERY_S:
                    last_discover = now
                    self._discover()
                    self._warn_missing()
                try:
                    event = self._queue.get(timeout=0.5)
                except queue.Empty:
                    event = None
                if event is not None:
                    self._on_event(event)
                for symbol, c in list(self._covering.items()):
                    if self._clock() - c.last_data > STALE_S:
                        self._close(symbol, f"stale: no {MARKETS[symbol].book_step}-step book for {STALE_S:.0f}s")
                self._drop.maybe_flush()
            reason = "window_end"
        except KeyboardInterrupt:
            reason = "interrupted"
        finally:
            for listener in self._listeners.values():
                listener.stop()
            for symbol in list(self._covering):
                self._close(symbol, reason)
            self._drop.flush()
        return reason

    def _discover(self) -> None:
        try:
            targets = self._targets(self._port)
        except OSError:
            self._warn_once("no-chrome", "Chrome's debugging port isn't open; start the Vest Chrome app")
            return
        self._warned.discard("no-chrome")
        vest = [t for t in targets if on_vest(t.url)]
        if not vest and not self._listeners:
            self._warn_once("no-tab", "no Vest tab is open in the Vest Chrome window")
        for t in vest:
            if t.id not in self._listeners:
                self._warned.discard("no-tab")
                listener = self._listener(t, self._queue)
                self._listeners[t.id] = listener
                listener.start()

    def _warn_missing(self) -> None:
        if self._clock() - self._started < 30:
            return
        for symbol in self._symbols:
            if symbol not in self._ever_covered:
                self._warn_once(
                    f"missing-{symbol}",
                    f"no {MARKETS[symbol].book_step}-step book for {symbol} yet; is a tab open on it? "
                    "(if one is, Vest may have changed that market's price step)",
                )

    def _on_event(self, e: TapEvent) -> None:
        if e.kind == "frame":
            self._current_tab = e.target_id
            self.router.handle(e.data, e.recv_ms)
        elif e.kind == "attached":
            self._log(f"listening to tab {e.data}")
        elif e.kind == "reloaded":
            self._log(e.data)
        elif e.kind == "socket_closed":
            self._log("a page's connection closed (the page reconnects by itself)")
        elif e.kind == "detached":
            self._listeners.pop(e.target_id, None)
            self._log(f"stopped listening to a tab ({e.data})")
            for symbol, c in list(self._covering.items()):
                c.tabs.discard(e.target_id)
                if not c.tabs:
                    self._close(symbol, f"tab detached: {e.data}")

    def _receiving(self, symbol: str, recv_ms: int) -> None:
        c = self._covering.get(symbol)
        if c is None:
            self._drop.cover(symbol, True, recv_ms, "receiving")
            c = self._covering[symbol] = _Covering(recv_ms, self._clock(), recv_ms)
            self._ever_covered.add(symbol)
            self._log(f"receiving {symbol}")
        c.last_data = self._clock()
        c.last_ms = max(c.last_ms, recv_ms)
        c.tabs.add(self._current_tab)

    def _close(self, symbol: str, reason: str) -> None:
        c = self._covering.pop(symbol, None)
        if c is None:
            return
        closed_ms = c.last_ms
        self._drop.cover(symbol, False, closed_ms, reason)
        self.coverage.append((symbol, c.opened_ms, closed_ms, reason))
        if reason != "window_end":
            self._log(f"not receiving {symbol}: {reason}")

    def _warn_once(self, key: str, text: str) -> None:
        if key not in self._warned:
            self._warned.add(key)
            self._log(text)


@dataclass(frozen=True, slots=True)
class Recording:
    path: Path
    reason: str


def record(
    symbols: list[str],
    root: Path,
    *,
    start: datetime | None = None,
    until: datetime | None = None,
    port: int = DEBUG_PORT,
) -> Recording:
    """Record `symbols` to one drop file under `root`, from `start` (default now) to
    `until` (default Ctrl-C). Holds the recorder lock throughout, the wait included.
    """
    require_known(set(symbols))
    with RecorderLock(root):
        if start is not None and datetime.now(ET) < start:
            log(f"waiting for the window to open at {start.astimezone(ET):%H:%M} ET")
            sleep_until(start)
        drop = DropWriter(root, symbols, now_ms=now_ms())
        until_s = float("inf") if until is None else until.timestamp()
        tap = Tap(drop, symbols, until_s=until_s, port=port, log=log)
        ends = "Ctrl-C" if until is None else f"{until.astimezone(ET):%H:%M} ET"
        log(f"listening through Chrome (port {port}) for {', '.join(symbols)} until {ends}")
        log(f"raw file: {drop.path}")
        reason = "error"
        try:
            reason = tap.run()
            if reason == "interrupted":
                log("interrupted; everything received so far is saved")
        finally:
            drop.close(now_ms(), reason)
            c = tap.router.counts
            log(
                f"done: {c.prints:,} prints, {c.ticks:,} ticker, {c.bbo:,} best bid/ask changes; "
                f"{c.duplicates:,} duplicate frames skipped; {c.private:,} private, "
                f"{c.other_book_steps:,} coarser-book and "
                f"{c.other_markets:,} other-market frames dropped; {c.anomalies} unreadable (kept raw)"
            )
            print_summary(summarize(drop.path))
        return Recording(drop.path, reason)

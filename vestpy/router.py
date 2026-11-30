"""Decide which of the Vest page's websocket frames go into the drop file.

Kept, for the configured symbols only: public prints and tickers exactly as
received, and a best bid/ask line when the top of the finest book changes. A
frame on one of those channels that can't be read is kept raw. Everything else
is dropped, including private account frames.
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, cast

from vestpy.markets import MARKETS, require_known
from vestpy.messages import TopOfBook, UnexpectedShape, parse_depth, parse_prints, parse_ticker

BOOK_STEP = {symbol: m.book_step for symbol, m in MARKETS.items()}
REMEMBER_PRINTS = 200_000
REMEMBER_TICKERS = 10_000


class DropSink(Protocol):
    def frame(self, raw: str, recv_ms: int) -> None: ...
    def bbo(self, top: TopOfBook, recv_ms: int, book: str | None) -> None: ...


class _Recent:
    def __init__(self, limit: int) -> None:
        self._order: deque[str] = deque()
        self._keys: set[str] = set()
        self._limit = limit

    def __contains__(self, key: str) -> bool:
        return key in self._keys

    def add(self, key: str) -> None:
        if key in self._keys:
            return
        self._keys.add(key)
        self._order.append(key)
        if len(self._order) > self._limit:
            self._keys.discard(self._order.popleft())


@dataclass
class RouterCounts:
    prints: int = 0
    ticks: int = 0
    bbo: int = 0
    duplicates: int = 0
    other_book_steps: int = 0
    other_markets: int = 0
    private: int = 0
    ignored: int = 0
    anomalies: int = 0


class FrameRouter:
    def __init__(
        self,
        drop: DropSink,
        symbols: set[str],
        log: Callable[[str], None] = print,
        on_data: Callable[[str, int], None] = lambda _symbol, _ms: None,
    ) -> None:
        require_known(symbols)
        self._drop = drop
        self._symbols = symbols
        self._log = log
        self._on_data = on_data
        self._last_bbo: dict[str, tuple[str, str, str, str]] = {}
        self._book_ts: dict[str, int] = {}
        self._book_keys_at_ts: dict[str, set[tuple[str, str, str, str]]] = {}
        self._print_ids: dict[str, _Recent] = {}
        self._ticker_ts: dict[str, _Recent] = {}
        self.counts = RouterCounts()
        self._reported: set[str] = set()

    def handle(self, raw: str, recv_ms: int) -> str | None:
        """Route one frame; returns its symbol if it is a configured symbol's print, ticker or book frame."""
        try:
            parsed: object = json.loads(raw)
        except json.JSONDecodeError:
            self.counts.ignored += 1
            return None
        if not isinstance(parsed, dict):
            self.counts.ignored += 1
            return None
        msg = cast(dict[str, object], parsed)
        channel = msg.get("channel")
        if not isinstance(channel, str):
            self.counts.ignored += 1
            return None
        symbol, at, kind = channel.partition("@")
        if not at:
            self.counts.private += 1
            return None
        if symbol not in self._symbols:
            self.counts.other_markets += 1
            return None
        if kind == "trades_batch":
            self._prints(symbol, channel, msg, raw, recv_ms)
        elif kind == "ticker":
            self._ticker(symbol, channel, msg, raw, recv_ms)
        elif kind == "depth" or kind.startswith("depth_"):
            # The page always subscribes the finest step, plus any coarser one picked on screen.
            step = BOOK_STEP[symbol]
            if kind != f"depth_{step}":
                self.counts.other_book_steps += 1
                return symbol
            try:
                top = parse_depth(symbol, msg)
            except UnexpectedShape as e:
                self._drop.frame(raw, recv_ms)
                self._anomaly(channel, str(e))
                return symbol
            # Only the finest book counts as coverage: tickers also arrive for markets that
            # aren't on screen. Called first, so coverage opens before anything it covers.
            self._on_data(symbol, recv_ms)
            self._book(symbol, step, top, recv_ms)
        else:
            self.counts.ignored += 1
            return None
        return symbol

    def _prints(self, symbol: str, channel: str, msg: dict[str, object], raw: str, recv_ms: int) -> None:
        try:
            prints = parse_prints(symbol, msg)
        except UnexpectedShape as e:
            self._drop.frame(raw, recv_ms)
            self._anomaly(channel, str(e))
            return
        # Two tabs on one market receive the same frames. One with any new print is kept whole.
        seen = self._print_ids.setdefault(symbol, _Recent(REMEMBER_PRINTS))
        new = [p for p in prints if p.print_id not in seen]
        if prints and not new:
            self.counts.duplicates += 1
            return
        self._drop.frame(raw, recv_ms)
        for p in new:
            seen.add(p.print_id)
        self.counts.prints += len(new)

    def _ticker(self, symbol: str, channel: str, msg: dict[str, object], raw: str, recv_ms: int) -> None:
        try:
            tick = parse_ticker(symbol, msg)
        except UnexpectedShape as e:
            self._drop.frame(raw, recv_ms)
            self._anomaly(channel, str(e))
            return
        # A second tab's copy carries the same tsMs.
        seen = self._ticker_ts.setdefault(symbol, _Recent(REMEMBER_TICKERS))
        key = str(tick.ts_ms)
        if key in seen:
            self.counts.duplicates += 1
            return
        seen.add(key)
        self._drop.frame(raw, recv_ms)
        self.counts.ticks += 1

    def _book(self, symbol: str, step: str, top: TopOfBook | None, recv_ms: int) -> None:
        if top is None:
            return
        key = (top.bid, top.bid_qty, top.ask, top.ask_qty)
        # Skip a second tab's late copy, so the lines never jump back in time. Different tops
        # in the same millisecond are all kept.
        if top.ts_ms is not None:
            last_ts = self._book_ts.get(symbol)
            if last_ts is not None and (
                top.ts_ms < last_ts or (top.ts_ms == last_ts and key in self._book_keys_at_ts[symbol])
            ):
                self.counts.duplicates += 1
                return
            if last_ts is None or top.ts_ms > last_ts:
                self._book_ts[symbol] = top.ts_ms
                self._book_keys_at_ts[symbol] = set()
            self._book_keys_at_ts[symbol].add(key)
        if self._last_bbo.get(symbol) == key:
            return
        self._last_bbo[symbol] = key
        self._drop.bbo(top, recv_ms, step)
        self.counts.bbo += 1

    def _anomaly(self, channel: str, detail: str) -> None:
        """Count an unreadable frame and log it once per channel.

        The caller has kept it raw: that is the only copy, so stopping would only lose
        data. An unreadable book frame adds no bid/ask line or coverage, so the gap shows.
        """
        self.counts.anomalies += 1
        if channel not in self._reported:
            self._reported.add(channel)
            self._log(f"can't read a {channel} message ({detail}); kept raw, recording continues")

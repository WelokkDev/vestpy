"""Finished bars: Vest's chart candles passed on, or bars built from its trades."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from vestpy.messages import Candle, ChartCandles, ExactPrint
from vestpy.prices.events import Bar

# Trades arrive up to ~0.4 s behind other channels' stamps, so those close a bar only this much late.
QUIET_GRACE_MS = 1000
# Trades start arriving a network trip after the page subscribes: the first bar starts this much later.
START_MARGIN_MS = 2000


class ChartBars:
    """Vest's candles from the chart's messages, each sent once the next one starts. Missing
    candles are never made up: the next one sent says `after_gap`."""

    def __init__(self, symbol: str, interval: str, emit: Callable[[Bar], None]) -> None:
        self._symbol = symbol
        self._interval = interval
        self._emit = emit
        self._forming: int | None = None  # start of the candle forming in the last message
        self._sent_until: int | None = None  # end of the last candle sent, live or history
        self._first_live: int | None = None

    def _bar(self, c: Candle, roll: Decimal | None, *, after_gap: bool = False) -> Bar:
        return Bar(
            self._symbol, self._interval, c.start_ms, c.end_ms, c.open, c.high, c.low, c.close, c.volume,
            "chart", after_gap=after_gap, roll_adjustment=roll,
        )

    def history(self, candles: list[Candle], roll: Decimal | None) -> tuple[Bar, ...]:
        """Finished bars, oldest first: not the forming candle, nor any a live bar already covered."""
        if not candles:
            return ()
        forming = max(c.start_ms for c in candles)
        until = forming if self._first_live is None else min(forming, self._first_live)
        done = sorted((c for c in candles if c.end_ms <= until), key=lambda c: c.start_ms)
        bars = tuple(self._bar(c, roll) for c in {c.start_ms: c for c in done}.values())
        if bars and (self._sent_until is None or bars[-1].end_ms > self._sent_until):
            self._sent_until = bars[-1].end_ms
        return bars

    def update(self, u: ChartCandles) -> None:
        forming = self._forming
        p = u.previous
        if forming is None:
            self._forming = u.current.start_ms
            if self._sent_until is not None and p.start_ms == self._sent_until:
                self._send(self._bar(p, u.roll_adjustment))  # finished since the history was loaded
            return
        if u.current.start_ms <= forming:
            return  # the same candle forming, or an older message
        self._forming = u.current.start_ms
        if p.start_ms < forming:
            return
        if self._sent_until is not None and p.end_ms <= self._sent_until:
            return  # the history already gave it
        missing = p.start_ms != forming or (self._sent_until is not None and p.start_ms != self._sent_until)
        self._send(self._bar(p, u.roll_adjustment, after_gap=missing))

    def _send(self, bar: Bar) -> None:
        self._sent_until = bar.end_ms
        if self._first_live is None:
            self._first_live = bar.start_ms
        self._emit(bar)


@dataclass(slots=True)
class _Building:
    start_ms: int
    end_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    prints: int = 1

    def add(self, p: ExactPrint) -> None:
        self.high = max(self.high, p.price)
        self.low = min(self.low, p.price)
        self.close = p.price
        self.volume += p.qty
        self.prints += 1


class PrintBars:
    """Bars built from trades, on Vest's clock. No trade, no bar. Only intervals watched whole
    are sent; after a hole (trades stopped, a late trade) the next one says `after_gap`."""

    def __init__(
        self,
        symbol: str,
        interval: str,
        interval_ms: int,
        emit: Callable[[Bar], None],
        *,
        grace_ms: int = QUIET_GRACE_MS,
        start_margin_ms: int = START_MARGIN_MS,
    ) -> None:
        self._symbol = symbol
        self._interval = interval
        self._ms = interval_ms
        self._emit = emit
        self._grace_ms = grace_ms
        self._margin_ms = start_margin_ms
        self._on = False
        self._from: int | None = None  # the first bar watched whole, once known
        self._bar: _Building | None = None
        self._sent_until: int | None = None
        self._gap = False
        self.late = 0  # trades that came after their bar was sent

    def start(self) -> None:
        self._on = True

    def stop(self) -> None:
        if self._on:
            self._gap = True
        self._on, self._from, self._bar = False, None, None

    def _starting(self, vest_ms: int) -> None:
        if self._on and self._from is None:
            first = ((vest_ms + self._margin_ms) // self._ms + 1) * self._ms
            if self._sent_until is not None:
                first = max(first, self._sent_until)  # a bar already sent is never built again
            self._from = self._sent_until = first

    def clock(self, vest_ms: int, *, trades: bool = False) -> None:
        """Vest's time from the trades' own stamps (`trades`) or another channel's."""
        self._starting(vest_ms)
        bar = self._bar
        if bar is not None and vest_ms >= bar.end_ms + (0 if trades else self._grace_ms):
            self._send(bar)

    def add(self, p: ExactPrint) -> None:
        if not self._on:
            return
        self._starting(p.time_ms)
        assert self._from is not None and self._sent_until is not None
        if p.time_ms < self._from:
            return
        if p.time_ms < self._sent_until or (self._bar is not None and p.time_ms < self._bar.start_ms):
            self.late += 1
            self._gap = True
            return
        bar = self._bar
        if bar is not None and p.time_ms >= bar.end_ms:
            self._send(bar)
            bar = None
        if bar is None:
            start = p.time_ms // self._ms * self._ms
            self._bar = _Building(start, start + self._ms, p.price, p.price, p.price, p.price, p.qty)
        else:
            bar.add(p)

    def _send(self, b: _Building) -> None:
        self._bar = None
        self._sent_until = b.end_ms
        gap, self._gap = self._gap, False
        self._emit(
            Bar(
                self._symbol, self._interval, b.start_ms, b.end_ms, b.open, b.high, b.low, b.close, b.volume,
                "prints", after_gap=gap, prints=b.prints,
            )
        )

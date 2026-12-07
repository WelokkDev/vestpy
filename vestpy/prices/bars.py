"""Finished bars: Vest's chart candles passed on, or bars built from its trades."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal

from vestpy.messages import Candle, ChartCandles, ExactPrint
from vestpy.prices.events import Bar, Filled, Missing
from vestpy.trade.events import Event

# Trades arrive up to ~0.4 s behind other channels' stamps, so those close a bar only this much late.
QUIET_GRACE_MS = 1000
# Trades start arriving a network trip after the page subscribes: the first bar starts this much later.
START_MARGIN_MS = 2000
UNHEARD_TRADES = "trades weren't heard then, and Vest keeps none to build bars from"
SHORT_DOWNLOAD = "the chart's candle download doesn't reach back that far"


class ChartBars:
    """Vest's candles from the chart's messages, each sent once the next one starts. Missing
    candles are never made up.

    Those missed while the chart's channel was off (`went_off`: the page reconnecting) are
    filled from the chart's next candle download (`fill`). Until it comes, the candles after
    them are held, so bars go out in order; `give_up` sends those without it, and tells each
    hole as `Missing`. A hole with the channel on throughout is only marked: the next candle
    sent says `after_gap`.
    """

    def __init__(self, symbol: str, interval: str, emit: Callable[[Event], None]) -> None:
        self._symbol = symbol
        self._interval = interval
        self._emit = emit
        self._forming: int | None = None  # start of the candle forming in the last message
        self._sent_until: int | None = None  # end of the last candle sent, live, history or filled
        self._first_live: int | None = None
        self._off = False  # the channel went off since the last candle that followed on
        self._held: list[Bar] = []  # finished after a hole, until a download fills it
        self._hole_from: int | None = None  # where that hole starts
        self._unsure = False  # the next bar sent follows a `Missing`

    @property
    def holding(self) -> bool:
        return bool(self._held)

    def went_off(self) -> None:
        self._off = True

    def wants_candles(self) -> bool:
        """A candle download could fill what the channel missed."""
        return self._off or bool(self._held)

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
                self._take(self._bar(p, u.roll_adjustment), self._sent_until)  # finished since the history was loaded
            return
        if u.current.start_ms <= forming:
            return  # the same candle forming, or an older message
        self._forming = u.current.start_ms
        if p.start_ms < forming:
            return
        until = self._held[-1].end_ms if self._held else self._sent_until
        if until is not None and p.end_ms <= until:
            return  # the history or a download already gave it
        self._take(self._bar(p, u.roll_adjustment), forming if until is None else until)

    def _take(self, bar: Bar, expected: int) -> None:
        """A finished candle newer than any sent or held, due to start at `expected`."""
        if self._held:
            self._held.append(bar)  # behind a hole not yet filled
        elif bar.start_ms == expected:
            self._off = False
            self._send(bar)
        elif self._off:
            self._hole_from = expected
            self._held.append(bar)
        else:
            self._send(replace(bar, after_gap=True))

    def fill(self, candles: list[Candle], roll: Decimal | None) -> None:
        """A candle download while candles may have been missed: what it has of them goes out
        as one `Filled`, then the held candles it doesn't reach."""
        start = self._hole_from if self._held else self._sent_until if self._sent_until is not None else self._forming
        if not self.wants_candles() or not candles or start is None:
            return
        forming = max(c.start_ms for c in candles)
        reach = min(c.start_ms for c in candles)
        got = {c.start_ms: self._bar(c, roll) for c in candles if c.start_ms >= start and c.end_ms <= forming}
        held, self._held, self._hole_from = self._held, [], None
        for b in held:
            if b.start_ms < forming:
                got.setdefault(b.start_ms, b)  # heard live, though the download lacks it
        filled = sorted(got.values(), key=lambda b: b.start_ms)
        if reach > start:
            self._emit(Missing(self._symbol, self._interval, start, min([reach, *(b.start_ms for b in filled[:1])]), SHORT_DOWNLOAD))
            self._unsure = True
        if filled:
            if self._unsure:
                filled[0], self._unsure = replace(filled[0], after_gap=True), False
            self._emit(Filled(self._symbol, self._interval, tuple(filled)))
        self._sent_until = max(forming, self._sent_until or forming)
        for b in held:
            if b.start_ms >= forming:
                self._take(b, self._sent_until)

    def give_up(self, why: str) -> None:
        """Send the held candles without a download: each hole is told as `Missing`, and the
        candle after it says `after_gap`."""
        held, self._held = self._held, []
        expected, self._hole_from = self._hole_from, None
        for b in held:
            if expected is not None and b.start_ms > expected:
                self._emit(Missing(self._symbol, self._interval, expected, b.start_ms, why))
                b = replace(b, after_gap=True)
            self._send(b)
            expected = b.end_ms

    def _send(self, bar: Bar) -> None:
        if self._unsure:
            bar, self._unsure = replace(bar, after_gap=True), False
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
    are sent; after a hole (trades stopped, a late trade) the next one says `after_gap`. Trades
    that stopped and came back are told as `Missing`, from the bar they stopped in to the first
    watched whole again: Vest keeps no trades to build those from."""

    def __init__(
        self,
        symbol: str,
        interval: str,
        interval_ms: int,
        emit: Callable[[Event], None],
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
        self._heard: int | None = None  # Vest's time, the latest heard
        self._lost_from: int | None = None  # where bars stopped being watched whole, until watched again
        self.late = 0  # trades that came after their bar was sent

    def start(self) -> None:
        self._on = True

    def stop(self) -> None:
        if self._on:
            self._gap = True
            if self._from is not None and self._heard is not None and self._lost_from is None:
                lost = self._bar.start_ms if self._bar is not None else self._heard // self._ms * self._ms
                self._lost_from = lost if self._sent_until is None else max(lost, self._sent_until)
        self._on, self._from, self._bar = False, None, None

    def _starting(self, vest_ms: int) -> None:
        if self._on and self._from is None:
            first = ((vest_ms + self._margin_ms) // self._ms + 1) * self._ms
            if self._sent_until is not None:
                first = max(first, self._sent_until)  # a bar already sent is never built again
            self._from = self._sent_until = first
            lost, self._lost_from = self._lost_from, None
            if lost is not None and lost < first:
                self._emit(Missing(self._symbol, self._interval, lost, first, UNHEARD_TRADES))

    def clock(self, vest_ms: int, *, trades: bool = False) -> None:
        """Vest's time from the trades' own stamps (`trades`) or another channel's."""
        self._heard = vest_ms if self._heard is None else max(self._heard, vest_ms)
        self._starting(vest_ms)
        bar = self._bar
        if bar is not None and vest_ms >= bar.end_ms + (0 if trades else self._grace_ms):
            self._send(bar)

    def add(self, p: ExactPrint) -> None:
        if not self._on:
            return
        self._heard = p.time_ms if self._heard is None else max(self._heard, p.time_ms)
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

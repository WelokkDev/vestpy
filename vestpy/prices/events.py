"""The price stream's events. Times are Vest's stamps in ms; amounts are exact decimals."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal

from vestpy.session import ET
from vestpy.trade.events import Event, print_event

type BarSource = Literal["chart", "prints"]


def _clock(ms: int, *, millis: bool = False) -> str:
    at = datetime.fromtimestamp(ms / 1000, ET)
    return at.strftime("%H:%M:%S.%f")[:-3] if millis else at.strftime("%H:%M:%S")


@dataclass(frozen=True, slots=True)
class Quote(Event):
    """The best bid or ask changed, in price or size."""

    symbol: str
    bid: Decimal
    bid_qty: Decimal
    ask: Decimal
    ask_qty: Decimal
    ts_ms: int | None  # Vest's stamp, when it gave one
    chrome_ms: int | None = None  # when Chrome received it, on this machine's clock, once Chrome's clock is known

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / 2

    def __str__(self) -> str:
        return f"{self.symbol} bid {self.bid} ({self.bid_qty})  ask {self.ask} ({self.ask_qty})"


@dataclass(frozen=True, slots=True)
class TapePrint(Event):
    """A print on Vest's public tape: someone's fill, not one of ours."""

    symbol: str
    print_id: str
    time_ms: int
    price: Decimal
    qty: Decimal
    side: str  # "buy" or "sell", as Vest reports it

    def __str__(self) -> str:
        return f"{self.symbol} print {self.side} {self.qty} at {self.price} ({_clock(self.time_ms, millis=True)})"


@dataclass(frozen=True, slots=True)
class Bar(Event):
    """A finished bar, start_ms <= t < end_ms. "chart" bars are Vest's candles, which look
    mid-based; "prints" bars are built from trades. `after_gap`: bars before it may be missing
    (a `Missing` before it says which, when the stream knows)."""

    symbol: str
    interval: str
    start_ms: int
    end_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    source: BarSource
    after_gap: bool = False
    prints: int | None = None  # "prints" bars
    roll_adjustment: Decimal | None = None  # "chart" bars, as Vest sends it; meaning unknown

    def __str__(self) -> str:
        gap = ", after a gap" if self.after_gap else ""
        return (
            f"{self.symbol} {self.interval} bar {_clock(self.start_ms)}-{_clock(self.end_ms)}"
            f"  O {self.open}  H {self.high}  L {self.low}  C {self.close}  V {self.volume} ({self.source}{gap})"
        )


@dataclass(frozen=True, slots=True)
class Filled(Event):
    """Candles the chart's channel missed while it was off (the page reconnecting), from the
    chart's next candle download, oldest first: Vest's own candles, sent late. Live bars follow on."""

    symbol: str
    interval: str
    bars: tuple[Bar, ...]

    def __str__(self) -> str:
        first, last = self.bars[0], self.bars[-1]
        return (
            f"{self.symbol} {self.interval} candles {_clock(first.start_ms)}-{_clock(last.end_ms)} missed while"
            f" disconnected, filled from the chart's download: {len(self.bars)} bars, last close {last.close}"
        )


@dataclass(frozen=True, slots=True)
class Missing(Event):
    """Bars or ticks that can't be had: start_ms <= t < end_ms went unheard, and nothing Vest keeps
    fills it. `interval` is "ticks" for ticks. The next bar says `after_gap`."""

    symbol: str
    interval: str
    start_ms: int
    end_ms: int
    why: str

    def __str__(self) -> str:
        return f"{self.symbol} {self.interval} {_clock(self.start_ms)}-{_clock(self.end_ms)} can't be had: {self.why}"


@dataclass(frozen=True, slots=True)
class History(Event):
    """The finished candles the chart loaded with the page, oldest first. Live bars follow on."""

    symbol: str
    interval: str
    bars: tuple[Bar, ...]

    def __str__(self) -> str:
        if not self.bars:
            return f"{self.symbol} {self.interval} history: none"
        first, last = self.bars[0], self.bars[-1]
        span = f"{datetime.fromtimestamp(first.start_ms / 1000, ET):%m-%d %H:%M} to {_clock(last.end_ms)}"
        return f"{self.symbol} {self.interval} history: {len(self.bars)} bars, {span}, last close {last.close}"


def print_but_ticks(event: Event) -> None:
    """`connect`'s default listener."""
    if not isinstance(event, (Quote, TapePrint)):
        print_event(event)

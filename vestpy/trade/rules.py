"""What an entry is, and when it may not be sent. Pure checks: nothing here touches the page."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from vestpy.markets import Market, Trading
from vestpy.messages import TopOfBook

Side = Literal["buy", "sell"]

TAKER_FEE = Decimal("0.000025")


class Refused(Exception):
    """Not sent: the order or the page failed a check."""


@dataclass(frozen=True, slots=True)
class Limits:
    """No defaults: every limit is a decision."""

    account: str  # exactly as the page's account menu shows it, e.g. "Account 02 Instant"
    max_size: Decimal
    max_loss: Decimal  # dollars lost if the stop fills at its price, fees included
    max_leverage: int

    def __post_init__(self) -> None:
        if not re.fullmatch(r"Account \d+ \w+", self.account):
            raise ValueError('account must be the full name on the page, like "Account 02 Instant"')


@dataclass(frozen=True, slots=True)
class Entry:
    """An order that opens a position. It can't be made without a stop."""

    side: Side
    size: Decimal
    sl: Decimal
    tp: Decimal | None
    price: Decimal | None  # None for a market order
    tif: str

    @property
    def kind(self) -> str:
        return "market" if self.price is None else "limit"

    def __str__(self) -> str:
        at = "" if self.price is None else f" at {self.price}"
        target = "" if self.tp is None else f", TP {self.tp}"
        return f"{self.side} {self.size} {self.kind}{at} {self.tif}, SL {self.sl}{target}"


def trading(market: Market) -> Trading:
    if market.trading is None:
        raise Refused(f"{market.symbol} can only be recorded")
    return market.trading


def worst_loss(entry: Entry, market: Market, limits: Limits, book: TopOfBook) -> Decimal:
    """What the entry loses at its stop, fees included. Raises Refused if it breaks a rule."""
    bid, ask = Decimal(book.bid), Decimal(book.ask)
    buying = entry.side == "buy"
    step, tick = trading(market).size_step, Decimal(market.book_step)
    if entry.size <= 0 or entry.size % step:
        raise Refused(f"size {entry.size} isn't a positive multiple of {step}")
    if entry.size > limits.max_size:
        raise Refused(f"size {entry.size} is over the limit of {limits.max_size}")
    for name, value in (("price", entry.price), ("sl", entry.sl), ("tp", entry.tp)):
        if value is not None and (value <= 0 or value % tick):
            raise Refused(f"{name} {value} isn't a positive multiple of {tick}")
    if entry.price is not None and (entry.price >= ask if buying else entry.price <= bid):
        raise Refused(f"a {entry.side} limit at {entry.price} would fill immediately (bid {bid}, ask {ask})")
    # A market order fills at one side of the book, but its stop can trigger from the other.
    nearest = entry.price or (bid if buying else ask)
    fill = entry.price or (ask if buying else bid)
    if entry.sl >= nearest if buying else entry.sl <= nearest:
        raise Refused(f"the stop {entry.sl} is on the wrong side of {nearest}")
    if entry.tp is not None and (entry.tp <= fill if buying else entry.tp >= fill):
        raise Refused(f"the target {entry.tp} is on the wrong side of {fill}")
    loss = abs(fill - entry.sl) * entry.size + (fill + entry.sl) * entry.size * TAKER_FEE
    if loss > limits.max_loss:
        raise Refused(f"the stop would lose ${loss:.2f}, over the limit of ${limits.max_loss}")
    return loss

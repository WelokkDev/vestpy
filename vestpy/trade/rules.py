"""What an entry is, and when it may not be sent. Pure checks: nothing here touches the page."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Literal

from vestpy.markets import Market, Trading
from vestpy.messages import TopOfBook
from vestpy.trade.account import Order, Position

Side = Literal["buy", "sell"]


class Refused(Exception):
    """Not sent: the order or the page failed a check."""


class Passed(Refused):
    """Not sent: the price passed the stop entry's trigger while the page was disconnected, and
    vestpy never sends one late."""


@dataclass(frozen=True, slots=True)
class Limits:
    """No defaults: every limit is a decision."""

    account: str  # as the page's account button ends, e.g. "Account 02 Instant", or "Account 01" for an evaluation
    max_size: Decimal
    max_loss: Decimal  # dollars lost if the stop fills at its price, fees included
    max_leverage: int

    def __post_init__(self) -> None:
        if not re.fullmatch(r"Account \d+( \w+)?", self.account):
            raise ValueError('account must be the full name on the page, like "Account 02 Instant" or "Account 01"')


@dataclass(frozen=True, slots=True)
class Entry:
    """An order that opens a position. It can't be made without a stop.

    With a trigger it is a stop entry: nothing goes to Vest until the price reaches
    the trigger, and then the same entry is sent without it.

    `keep_part` (limits only): a part fill is kept, with its stop active, and the
    rest of the order is cancelled. Without it a part fill is closed.
    """

    side: Side
    size: Decimal
    sl: Decimal
    tp: Decimal | None
    price: Decimal | None  # the limit price; None for a market order
    tif: str
    trigger: Decimal | None = None
    keep_part: bool = False

    def __post_init__(self) -> None:
        if self.keep_part and self.price is None:
            raise ValueError("keep_part is for limit orders: a market entry fills in full or not at all")

    @property
    def order_type(self) -> str:
        """What the form sends: "market" or "limit"."""
        return "market" if self.price is None else "limit"

    def triggered(self) -> Entry:
        return replace(self, trigger=None)

    def __str__(self) -> str:
        if self.trigger is None:
            kind = "market" if self.price is None else f"limit at {self.price}"
        else:
            kind = f"stop at {self.trigger}" + ("" if self.price is None else f", limit {self.price}")
        target = "" if self.tp is None else f", TP {self.tp}"
        part = ", keeps a part fill" if self.keep_part else ""
        return f"{self.side} {self.size} {kind} {self.tif}, SL {self.sl}{target}{part}"


@dataclass(frozen=True, slots=True)
class Ticket:
    """An entry and what Vest confirmed. A dry run, or a stop entry still waiting, has no order."""

    entry: Entry
    worst_loss: Decimal
    number: int  # the trader's count, so a ticket can be followed across updates
    order: Order | None = None
    position: Position | None = None

    def __str__(self) -> str:
        got = "" if self.order is None else f": {self.order.status} at {self.order.fill_price or '-'}"
        return f"#{self.number} {self.entry} (worst loss ${self.worst_loss:.4f}){got}"


def trading(market: Market) -> Trading:
    if market.trading is None:
        raise Refused(f"{market.symbol} can only be recorded")
    return market.trading


def watched(entry: Entry, book: TopOfBook) -> Decimal:
    """The price a stop entry watches: the one it could trade at, the ask for a buy and the bid for a sell."""
    return Decimal(book.ask if entry.side == "buy" else book.bid)


def reached(entry: Entry, book: TopOfBook) -> bool:
    if entry.trigger is None:
        raise ValueError("not a stop entry")
    price = watched(entry, book)
    return price >= entry.trigger if entry.side == "buy" else price <= entry.trigger


def worst_loss(entry: Entry, market: Market, limits: Limits, book: TopOfBook) -> Decimal:
    """What the entry loses at its stop, fees included. Raises Refused if it breaks a rule.

    A stop entry is judged as if the book had moved to its trigger, with today's spread.
    """
    bid, ask = Decimal(book.bid), Decimal(book.ask)
    buying = entry.side == "buy"
    terms = trading(market)
    step, tick = terms.size_step, Decimal(market.book_step)
    if entry.size <= 0 or entry.size % step:
        raise Refused(f"size {entry.size} isn't a positive multiple of {step}")
    if entry.size > limits.max_size:
        raise Refused(f"size {entry.size} is over the limit of {limits.max_size}")
    levels = (("trigger", entry.trigger), ("price", entry.price), ("sl", entry.sl), ("tp", entry.tp))
    for name, value in levels:
        if value is not None and (value <= 0 or value % tick):
            raise Refused(f"{name} {value} isn't a positive multiple of {tick}")
    if entry.trigger is not None:
        if reached(entry, book):
            raise Refused(f"the trigger {entry.trigger} has already been reached (bid {bid}, ask {ask})")
        if entry.price is not None and (entry.price < entry.trigger if buying else entry.price > entry.trigger):
            raise Refused(f"a {entry.side} stop limit's limit {entry.price} must be at or past its trigger {entry.trigger}")
        bid, ask = (entry.trigger - (ask - bid), entry.trigger) if buying else (entry.trigger, entry.trigger + (ask - bid))
    if entry.tif == "ALO" and entry.price is not None and (entry.price >= ask if buying else entry.price <= bid):
        raise Refused(f"a post-only {entry.side} limit at {entry.price} would fill immediately (bid {bid}, ask {ask})")
    # A limit fills at its price or better. Any entry fills on one side of the book, but
    # its stop can trigger from the other.
    fill = entry.price if entry.price is not None else ask if buying else bid
    nearest = min(fill, bid) if buying else max(fill, ask)
    if entry.sl >= nearest if buying else entry.sl <= nearest:
        raise Refused(f"the stop {entry.sl} is on the wrong side of {nearest}")
    if entry.tp is not None and (entry.tp <= fill if buying else entry.tp >= fill):
        raise Refused(f"the target {entry.tp} is on the wrong side of {fill}")
    loss = abs(fill - entry.sl) * entry.size + (fill + entry.sl) * entry.size * terms.taker_fee
    if loss > limits.max_loss:
        raise Refused(f"the stop would lose ${loss:.2f}, over the limit of ${limits.max_loss}")
    return loss

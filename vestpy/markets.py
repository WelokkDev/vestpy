"""Vest's markets: the few the recorder knows by their symbol and tick, and any market to trade
or watch, read from the list Vest's page downloads (`/v3/exchangeInfo`)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal

from vestpy.fields import UnexpectedShape, decimal, obj, objects, text


@dataclass(frozen=True, slots=True)
class Trading:
    """What placing orders needs; markets without it can only be recorded."""

    pages: tuple[str, ...]
    size_unit: str  # as the order form names it
    size_step: Decimal
    taker_fee: Decimal  # a fraction of the order's value


@dataclass(frozen=True, slots=True)
class Market:
    symbol: str  # as Vest's data names it, like "NDX-USD-PERP"
    book_step: str  # the price tick, as Vest writes it: the page always subscribes this step's book
    trading: Trading | None = None

    @property
    def book_channel(self) -> str:
        return f"{self.symbol}@depth_{self.book_step}"


NQ = Market("NDX-USD-PERP", "0.25")
GOLD = Market("GC-PERP", "0.1")
MARKETS: dict[str, Market] = {m.symbol: m for m in (NQ, GOLD)}


def require_known(symbols: set[str]) -> None:
    unknown = sorted(symbols - MARKETS.keys())
    if unknown:
        raise ValueError(f"no pinned market settings for {unknown}; add them to MARKETS in vestpy/markets.py")


def from_list(body: str, name: str) -> Market | None:
    """The market the page shows as `name` (like "NAS100-PERP"), from the body of Vest's market
    list, with what trading it needs; None if Vest lists no such market. UnexpectedShape if the
    list doesn't read."""
    try:
        listed: object = json.loads(body)
    except ValueError:
        raise UnexpectedShape("the market list isn't JSON") from None
    for entry in objects(obj(listed, "the market list"), "symbols"):
        if text(entry, "displaySymbol") != name:
            continue
        ticks = entry.get("tickSizes")
        if not isinstance(ticks, list) or not ticks or not isinstance(ticks[0], str):
            raise UnexpectedShape(f"{name}'s tickSizes don't read: {ticks!r}")
        places = entry.get("sizeDecimals")
        if not isinstance(places, int) or isinstance(places, bool) or not 0 <= places <= 18:
            raise UnexpectedShape(f"{name}'s sizeDecimals don't read: {places!r}")
        fee = decimal(entry, "takerFee")
        return Market(text(entry, "symbol"), ticks[0], Trading((f"/trade/{name}",), name, Decimal(1).scaleb(-places), fee))
    return None

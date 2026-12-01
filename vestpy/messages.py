"""The Vest web page's websocket messages, parsed strictly.

Only shapes: nothing here talks to Vest. A change in Vest's format raises
UnexpectedShape instead of storing garbage.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from vestpy.fields import (
    UnexpectedShape,
    as_float,
    number,
    obj,
    objects,
    opt_number,
    opt_text,
    text,
)


@dataclass(frozen=True, slots=True)
class Print:
    """One public print from Vest's tape (other people's fills), not a trade of ours."""

    symbol: str
    print_id: str
    time_ms: int
    price: float
    qty: float
    quote_qty: float
    side: str


@dataclass(frozen=True, slots=True)
class Tick:
    symbol: str
    ts_ms: int
    mark: float
    index: float
    margin_mark: float | None
    funding_1h: float | None
    status: str
    capital_status: str | None


@dataclass(frozen=True, slots=True)
class TopOfBook:
    """Best bid and ask as Vest's own decimal text (never floats)."""

    symbol: str
    ts_ms: int | None
    bid: str
    bid_qty: str
    ask: str
    ask_qty: str


def parse_prints(symbol: str, msg: Mapping[str, object]) -> list[Print]:
    return [
        Print(
            symbol=symbol,
            print_id=text(t, "id"),
            time_ms=int(number(t, "time")),
            price=number(t, "price"),
            qty=number(t, "qty"),
            quote_qty=number(t, "quoteQty"),
            side=text(t, "side"),
        )
        for t in objects(msg, "data")
    ]


def parse_ticker(symbol: str, msg: Mapping[str, object]) -> Tick:
    d = obj(msg.get("data"), "ticker")
    if d.get("symbol") not in (None, symbol):
        raise UnexpectedShape(f"ticker for {d.get('symbol')!r} arrived on the {symbol} channel")
    ts_ms = _ts_ms(msg)
    if ts_ms is None:
        raise UnexpectedShape("ticker message has no tsMs")
    return Tick(
        symbol=symbol,
        ts_ms=ts_ms,
        mark=number(d, "markPrice"),
        index=number(d, "indexPrice"),
        margin_mark=opt_number(d, "marginMarkPrice"),
        funding_1h=opt_number(d, "oneHrFundingRate"),
        status=text(d, "status"),
        capital_status=opt_text(d, "capitalStatus"),
    )


def parse_depth(symbol: str, msg: Mapping[str, object]) -> TopOfBook | None:
    d = obj(msg.get("data"), "depth")
    bid = _best_level(d.get("bids"), "bids")
    ask = _best_level(d.get("asks"), "asks")
    if bid is None or ask is None:
        return None
    return TopOfBook(symbol, _ts_ms(msg), bid[0], bid[1], ask[0], ask[1])


def _ts_ms(msg: Mapping[str, object]) -> int | None:
    ts = msg.get("tsMs")
    return int(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else None


def _best_level(levels: object, side: str) -> tuple[str, str] | None:
    if not isinstance(levels, list):
        raise UnexpectedShape(f"depth {side} is not a list")
    for level in cast(list[object], levels):
        if not isinstance(level, list) or len(cast(list[object], level)) < 2:
            raise UnexpectedShape(f"depth {side} level has an unexpected shape: {level!r}")
        price, qty = cast(list[object], level)[:2]
        q = as_float(qty)
        if not isinstance(price, str) or not isinstance(qty, str) or as_float(price) is None or q is None:
            raise UnexpectedShape(f"depth {side} level is not decimal text: {level!r}")
        if q > 0:
            return price, qty
    return None

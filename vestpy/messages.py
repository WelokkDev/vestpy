"""The Vest web page's websocket messages, parsed strictly.

Only shapes: nothing here talks to Vest. A change in Vest's format raises
UnexpectedShape instead of storing garbage.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TypeGuard, cast

ORIGIN = "https://next.vestmarkets.com"


class UnexpectedShape(Exception):
    pass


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
    data = msg.get("data")
    if not isinstance(data, list):
        raise UnexpectedShape("trades_batch message has no data list")
    out: list[Print] = []
    for item in cast(list[object], data):
        t = _obj(item, "print")
        out.append(
            Print(
                symbol=symbol,
                print_id=_str(t, "id"),
                time_ms=int(_num(t, "time")),
                price=_num(t, "price"),
                qty=_num(t, "qty"),
                quote_qty=_num(t, "quoteQty"),
                side=_str(t, "side"),
            )
        )
    return out


def parse_ticker(symbol: str, msg: Mapping[str, object]) -> Tick:
    d = _obj(msg.get("data"), "ticker")
    if d.get("symbol") not in (None, symbol):
        raise UnexpectedShape(f"ticker for {d.get('symbol')!r} arrived on the {symbol} channel")
    ts = msg.get("tsMs")
    if not _is_number(ts):
        raise UnexpectedShape("ticker message has no tsMs")
    return Tick(
        symbol=symbol,
        ts_ms=int(cast(float, ts)),
        mark=_num(d, "markPrice"),
        index=_num(d, "indexPrice"),
        margin_mark=_opt_num(d, "marginMarkPrice"),
        funding_1h=_opt_num(d, "oneHrFundingRate"),
        status=_str(d, "status"),
        capital_status=_opt_str(d, "capitalStatus"),
    )


def parse_depth(symbol: str, msg: Mapping[str, object]) -> TopOfBook | None:
    d = _obj(msg.get("data"), "depth")
    bid = _best_level(d.get("bids"), "bids")
    ask = _best_level(d.get("asks"), "asks")
    if bid is None or ask is None:
        return None
    ts = msg.get("tsMs")
    return TopOfBook(symbol, int(ts) if _is_number(ts) else None, bid[0], bid[1], ask[0], ask[1])


def _best_level(levels: object, side: str) -> tuple[str, str] | None:
    if not isinstance(levels, list):
        raise UnexpectedShape(f"depth {side} is not a list")
    for level in cast(list[object], levels):
        if not isinstance(level, list) or len(cast(list[object], level)) < 2:
            raise UnexpectedShape(f"depth {side} level has an unexpected shape: {level!r}")
        price, qty = cast(list[object], level)[:2]
        q = _as_float(qty)
        if not isinstance(price, str) or not isinstance(qty, str) or _as_float(price) is None or q is None:
            raise UnexpectedShape(f"depth {side} level is not decimal text: {level!r}")
        if q > 0:
            return price, qty
    return None


def _as_float(v: object) -> float | None:
    if _is_number(v):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            return None
    return None


def _is_number(v: object) -> TypeGuard[int | float]:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _obj(v: object, what: str) -> dict[str, object]:
    if not isinstance(v, dict):
        raise UnexpectedShape(f"{what} is not an object: {v!r}")
    return cast(dict[str, object], v)


def _num(d: Mapping[str, object], key: str) -> float:
    v = d.get(key)
    if _is_number(v):
        return float(cast(float, v))
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            pass
    raise UnexpectedShape(f"field {key!r} is not a number: {v!r}")


def _opt_num(d: Mapping[str, object], key: str) -> float | None:
    return None if d.get(key) is None else _num(d, key)


def _str(d: Mapping[str, object], key: str) -> str:
    v = d.get(key)
    if not isinstance(v, str):
        raise UnexpectedShape(f"field {key!r} is not a string: {v!r}")
    return v


def _opt_str(d: Mapping[str, object], key: str) -> str | None:
    return None if d.get(key) is None else _str(d, key)

"""The Vest web page's websocket messages, parsed strictly.

Only shapes: nothing here talks to Vest. A change in Vest's format raises
UnexpectedShape instead of storing garbage.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import cast

from vestpy.fields import (
    UnexpectedShape,
    as_float,
    decimal,
    exact,
    number,
    obj,
    objects,
    opt_decimal,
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


@dataclass(frozen=True, slots=True)
class ExactPrint:
    """A print with Vest's amounts kept exactly, for adding up."""

    print_id: str
    time_ms: int
    price: Decimal
    qty: Decimal
    side: str  # "buy" or "sell", as Vest reports it


@dataclass(frozen=True, slots=True)
class Candle:
    """One of Vest's chart candles. It covers start_ms <= t < end_ms."""

    start_ms: int
    end_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass(frozen=True, slots=True)
class ChartCandles:
    """A chart message (`<symbol>@kline_<interval>`): the candle that last finished, and the one forming."""

    previous: Candle
    current: Candle
    roll_adjustment: Decimal | None  # meaning unknown; check it at a roll


def parse_exact_prints(msg: Mapping[str, object]) -> list[ExactPrint]:
    out: list[ExactPrint] = []
    for t in objects(msg, "data"):
        side = text(t, "side")
        if side not in ("buy", "sell"):
            raise UnexpectedShape(f"print side is {side!r}")
        out.append(ExactPrint(text(t, "id"), _int(t.get("time"), "time"), decimal(t, "price"), decimal(t, "qty"), side))
    return out


def parse_kline(msg: Mapping[str, object], interval_ms: int) -> ChartCandles:
    """Strictly: each candle must span exactly `interval_ms`, the interval its channel names."""
    d = obj(msg.get("data"), "kline")
    return ChartCandles(
        _candle(d.get("previous"), "previous", interval_ms),
        _candle(d.get("current"), "current", interval_ms),
        opt_decimal(d, "rollAdjustment"),
    )


def _candle(row: object, what: str, interval_ms: int) -> Candle:
    """`[start_ms, open, high, low, close, volume, end_ms, ...]`, amounts as decimal text."""
    if not isinstance(row, list) or len(cast(list[object], row)) < 7:
        raise UnexpectedShape(f"{what} candle has an unexpected shape: {row!r}")
    start, o, h, lo, c, v, end = cast(list[object], row)[:7]
    candle = Candle(
        _int(start, f"{what} start"),
        _int(end, f"{what} end"),
        exact(o, f"{what} open"),
        exact(h, f"{what} high"),
        exact(lo, f"{what} low"),
        exact(c, f"{what} close"),
        exact(v, f"{what} volume"),
    )
    if candle.end_ms - candle.start_ms != interval_ms:
        raise UnexpectedShape(f"{what} candle spans {candle.end_ms - candle.start_ms} ms, not {interval_ms}")
    return candle


def parse_kline_rows(payload: object, interval_ms: int) -> tuple[list[Candle], Decimal | None]:
    """The chart's candle download (`GET /v2/klines`): `{"data": [[start_ms, open, high, low,
    close, volume, end_ms, ...], ...], "rollAdjustment": ...}`. Amounts came as JSON numbers in
    2026-11; read the body with `json.loads(body, parse_float=Decimal)` to keep them as sent.
    Text is taken too. Each candle must span exactly `interval_ms`."""
    d = obj(payload, "klines")
    rows = d.get("data")
    if not isinstance(rows, list):
        raise UnexpectedShape("klines payload has no data list")
    candles: list[Candle] = []
    for row in cast(list[object], rows):
        if not isinstance(row, list) or len(cast(list[object], row)) < 7:
            raise UnexpectedShape(f"kline row has an unexpected shape: {row!r}")
        start, o, h, lo, c, v, end = cast(list[object], row)[:7]
        candle = Candle(
            _int(start, "start"), _int(end, "end"), _amount(o, "open"), _amount(h, "high"), _amount(lo, "low"),
            _amount(c, "close"), _amount(v, "volume"),
        )
        if candle.end_ms - candle.start_ms != interval_ms:
            raise UnexpectedShape(f"a candle spans {candle.end_ms - candle.start_ms} ms, not {interval_ms}")
        candles.append(candle)
    roll = d.get("rollAdjustment")
    return candles, None if roll is None else _amount(roll, "rollAdjustment")


def _amount(value: object, what: str) -> Decimal:
    """An amount as text, a whole number, or a Decimal (a JSON number read with parse_float=Decimal)."""
    if isinstance(value, str):
        return exact(value, what)
    if isinstance(value, Decimal) and value.is_finite():
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return Decimal(value)
    raise UnexpectedShape(f"{what} is not an amount: {value!r}")


def _int(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise UnexpectedShape(f"{what} is not a whole number: {value!r}")
    return value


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

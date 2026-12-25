"""The price stream: Vest's messages as captured 2026-12-01 (trades) and 2026-12-04 (chart), fed by hand."""

from __future__ import annotations

import functools
import importlib
import inspect
import json
import threading
import time
from contextlib import ExitStack
from decimal import Decimal
from typing import Any, NoReturn

import pytest
from rig import FILLED, LIMITS, PLACED, PRIVATE, TAB, Rig, account_msg, arm_stop, book_msg, hear
from test_reconnect import FLAT, reloads
from test_reconnect import socket as account_socket

from vestpy.cdp import Target
from vestpy.channels import Channels
from vestpy.downloads import Downloads
from vestpy.fields import UnexpectedShape
from vestpy.markets import NQ, Market
from vestpy.messages import Candle, ExactPrint, parse_exact_prints, parse_kline, parse_kline_rows
from vestpy.prices import Bar, History, Missing, Quote, TapePrint, Watching, setting, watch
from vestpy.prices.bars import ChartBars, PrintBars
from vestpy.prices.keeper import TradesTab
from vestpy.prices.stream import CHART_GRACE_S, PriceStream
from vestpy.trade.connect import _may_show_trades  # pyright: ignore[reportPrivateUsage]
from vestpy.trade.events import Event, HealthChanged, Note
from vestpy.trade.feed import LiveFeed
from vestpy.trade.health_watch import HealthWatch
from vestpy.trade.rules import Refused
from vestpy.trade.tab_hold import TabHold

D = Decimal
PUBLIC = "53.1"  # the page's public socket
TRADES = "NDX-USD-PERP@trades_batch"
BOOK = "NDX-USD-PERP@depth_0.25"

CHART_MSG: dict[str, Any] = {  # 2026-12-04, the chart on 1D
    "channel": "NDX-USD-PERP@kline_1d",
    "data": {
        "previous": [1796256000000, "27205.375", "27798.50", "27003.125", "27612.00", "918047.704600", 1796342400000],
        "current": [1796342400000, "27612.00", "27749.00", "26875.50", "26981.375", "833284.896894", 1796428800000],
        "rollAdjustment": "-290.25",
        "generation": 0,
    },
    "tsMs": 1796408964966,
}
TRADES_MSG: dict[str, Any] = {  # 2026-12-01 09:57 ET
    "channel": TRADES,
    "data": [
        {"id": "52626b07c7064aa6a5985d81dedc7bf6:128713135:0", "price": "27411.25", "qty": "0.1195",
         "quoteQty": "3275.644375", "side": "buy", "time": 1796137031148},
        {"id": "8a4c0430979640119e47ee21c3807f6e:128713136:0", "price": "27409.75", "qty": "0.2299",
         "quoteQty": "6301.501525", "side": "sell", "time": 1796137031148},
    ],
    "tsMs": 1796137031148,
}


def sent(feed: LiveFeed, method: str, *channels: str, socket: str = PUBLIC) -> None:
    payload = json.dumps({"method": method, "params": list(channels), "id": 1})
    feed.received({"method": "Network.webSocketFrameSent",
                   "params": {"requestId": socket, "response": {"opcode": 1, "payloadData": payload}}})


def trades_msg(*prints: tuple[str, int, str, str], ts: int | None = None) -> dict[str, Any]:
    """Prints as (id, time_ms, price, qty)."""
    data = [{"id": i, "price": px, "qty": q, "quoteQty": "0", "side": "buy", "time": t} for i, t, px, q in prints]
    return {"channel": TRADES, "data": data, "tsMs": ts if ts is not None else max(t for _, t, _, _ in prints)}


def chart_msg(previous: int, current: int, close: str = "100", interval: str = "1m", ms: int = 60_000) -> dict[str, Any]:
    def row(start: int) -> list[Any]:
        return [start, "100", "101", "99", close, "5", start + ms]

    return {"channel": f"NDX-USD-PERP@kline_{interval}", "data": {"previous": row(previous), "current": row(current)}, "tsMs": current + 1}


def a_print(t: int, price: str, qty: str = "1", pid: str | None = None) -> ExactPrint:
    return ExactPrint(pid or f"p{t}-{price}", t, D(price), D(qty), "buy")


def bars_of(events: list[Event]) -> list[Bar]:
    return [e for e in events if isinstance(e, Bar)]


# The setting


@pytest.mark.parametrize(("text", "kind", "interval"), [
    ("ticks", "ticks", None), (" Ticks ", "ticks", None),
    ("1m", "chart", "1m"), ("5m", "chart", "5m"), ("60s", "chart", "1m"), ("60m", "chart", "1h"), ("1d", "chart", "1d"),
    ("1s", "prints", "1s"), ("10s", "prints", "10s"), ("2m", "prints", "2m"), ("90s", "prints", "90s"), ("120s", "prints", "2m"),
])
def test_a_setting_is_ticks_or_an_interval_from_the_chart_or_built_from_trades(text: str, kind: str, interval: str | None) -> None:
    s = setting(text)
    assert (s.kind, s.interval, s.needs_trades) == (kind, interval, kind != "chart")


@pytest.mark.parametrize("text", ["", "tick", "5", "0s", "5 m", "7m", "3h", "1w", "-1m"])
def test_anything_else_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match="prices must be|divide an hour"):
        setting(text)


def test_a_capital_m_is_a_month_and_refused() -> None:
    with pytest.raises(ValueError, match="'1M' is a month in Vest's naming; for minutes write '1m'"):
        setting("1M")
    assert setting("1H").interval == "1h"


# Vest's messages


def test_a_chart_message_is_read_exactly() -> None:
    u = parse_kline(CHART_MSG, 86_400_000)
    assert u.previous == Candle(1796256000000, 1796342400000, D("27205.375"), D("27798.50"), D("27003.125"), D("27612.00"), D("918047.704600"))
    assert (u.current.start_ms, u.current.close, u.roll_adjustment) == (1796342400000, D("26981.375"), D("-290.25"))


@pytest.mark.parametrize("change", [
    {"previous": None},
    {"current": [1796342400000, "27612.00", "27749.00", "26875.50", "26981.375", "833284.896894"]},
    {"current": [1796342400000, 27612.0, "27749.00", "26875.50", "26981.375", "833284.896894", 1796428800000]},
    {"current": ["1796342400000", "27612.00", "27749.00", "26875.50", "26981.375", "833284.896894", 1796428800000]},
    {"current": [1796342400000, "27612.00", "27749.00", "26875.50", "26981.375", "833284.896894", 1796428799999]},
])
def test_a_chart_message_that_does_not_fit_is_refused(change: dict[str, Any]) -> None:
    with pytest.raises(UnexpectedShape):
        parse_kline({**CHART_MSG, "data": {**CHART_MSG["data"], **change}}, 86_400_000)


def test_prints_are_read_exactly() -> None:
    a, b = parse_exact_prints(TRADES_MSG)
    assert (a.price, a.qty, a.side, a.time_ms) == (D("27411.25"), D("0.1195"), "buy", 1796137031148)
    assert (b.price, b.qty, b.side) == (D("27409.75"), D("0.2299"), "sell")
    with pytest.raises(UnexpectedShape):
        parse_exact_prints({"data": [{**TRADES_MSG["data"][0], "side": "BUY"}]})
    with pytest.raises(UnexpectedShape):
        parse_exact_prints({"data": [{**TRADES_MSG["data"][0], "price": 27411.25}]})


# Which channels the page has on


def test_channels_follow_what_the_page_sends() -> None:
    ch = Channels()
    assert ch.state(TRADES) is None
    assert ch.sent(PUBLIC, json.dumps({"method": "SUBSCRIBE", "params": [TRADES, BOOK], "id": 1}))
    assert (ch.state(TRADES), ch.state(BOOK)) == (True, True)
    assert not ch.sent(PUBLIC, json.dumps({"method": "SUBSCRIBE", "params": [TRADES]}))  # nothing new
    assert ch.sent(PUBLIC, json.dumps({"method": "UNSUBSCRIBE", "params": [TRADES]}))
    assert (ch.state(TRADES), ch.state(BOOK)) == (False, True)
    assert not ch.received(PUBLIC, TRADES)  # a message already on its way doesn't turn it back on
    assert ch.state(TRADES) is False
    assert ch.on() == {BOOK}


def test_a_channel_heard_but_never_mentioned_was_on_before_we_attached() -> None:
    ch = Channels()
    assert ch.received(PUBLIC, BOOK) and ch.state(BOOK) is True
    assert not ch.received(PUBLIC, BOOK)
    assert not ch.received(PUBLIC, "account_state")  # the account's aren't tracked
    assert ch.state("account_state") is None


def test_a_closed_socket_takes_its_channels_with_it() -> None:
    ch = Channels()
    ch.sent(PUBLIC, json.dumps({"method": "SUBSCRIBE", "params": [BOOK]}))
    ch.sent(PUBLIC, json.dumps({"method": "UNSUBSCRIBE", "params": [TRADES]}))
    assert ch.closed(PUBLIC) and not ch.closed(PUBLIC)
    assert (ch.state(BOOK), ch.state(TRADES)) == (None, None)


@pytest.mark.parametrize("payload", ["not json", "[]", '{"method": "PING", "params": []}', '{"method": "SUBSCRIBE", "params": "x"}',
                                     '{"method": "SUBSCRIBE", "params": ["account_state", 7]}'])
def test_other_messages_change_nothing(payload: str) -> None:
    ch = Channels()
    assert not ch.sent(PUBLIC, payload)
    assert ch.on() == set()


# Chart candles


def test_chart_candles_are_sent_once_finished_and_never_made_up() -> None:
    sent: list[Event] = []
    bars = ChartBars("NDX-USD-PERP", "1m", sent.append)

    def update(previous: int, current: int, close: str = "100") -> None:
        bars.update(parse_kline(chart_msg(previous, current, close), 60_000))

    update(0, 60_000)  # the first message only says what is forming
    update(0, 60_000, "100.125")  # still forming
    assert bars_of(sent) == []
    update(60_000, 120_000, "100.375")
    [bar] = bars_of(sent)
    assert (bar.start_ms, bar.end_ms, bar.open, bar.high, bar.low, bar.close, bar.volume) == (60_000, 120_000, D("100"), D("101"), D("99"), D("100.375"), D("5"))
    assert (bar.source, bar.after_gap, bar.interval) == ("chart", False, "1m")
    update(60_000, 120_000)  # an older message changes nothing
    update(240_000, 300_000)  # 120 000 and 180 000 went by unheard
    assert [(b.start_ms, b.after_gap) for b in bars_of(sent)] == [(60_000, False), (240_000, True)]


# Bars built from trades


def test_bars_from_trades_are_whole_intervals_only() -> None:
    sent: list[Event] = []
    bars = PrintBars("NDX-USD-PERP", "1s", 1000, sent.append, grace_ms=500, start_margin_ms=0)
    bars.add(a_print(9_000, "1"))  # trades aren't on yet
    bars.start()
    bars.clock(10_250)  # the bar running now is partial
    bars.add(a_print(10_600, "1"))
    for t, px, q in ((11_000, "100", "1"), (11_400, "102", "2"), (11_999, "99", "0.5")):
        bars.add(a_print(t, px, q))
    bars.clock(12_499)
    assert bars_of(sent) == []
    bars.clock(12_500)
    [bar] = bars_of(sent)
    assert (bar.start_ms, bar.end_ms, bar.open, bar.high, bar.low, bar.close, bar.volume, bar.prints) == (
        11_000, 12_000, D("100"), D("102"), D("99"), D("99"), D("3.5"), 3)
    assert (bar.source, bar.after_gap) == ("prints", False)


def test_an_interval_without_trades_has_no_bar_and_a_late_trade_marks_a_gap() -> None:
    sent: list[Event] = []
    bars = PrintBars("NDX-USD-PERP", "1s", 1000, sent.append, grace_ms=500, start_margin_ms=0)
    bars.start()
    bars.clock(10_000)  # 10 000 is a boundary: the bar starting there is still partial
    bars.add(a_print(11_000, "100"))
    bars.add(a_print(12_000, "101"))  # a trade on a boundary starts the next bar, and sends this one
    bars.add(a_print(11_900, "50"))  # too late for its bar
    bars.add(a_print(14_100, "102"))  # nothing traded in 13 000-14 000
    bars.clock(15_500)
    assert [(b.start_ms, b.close, b.after_gap) for b in bars_of(sent)] == [(11_000, D("100"), False), (12_000, D("101"), True), (14_000, D("102"), False)]
    assert bars.late == 1


def test_when_trades_stop_the_bar_being_built_is_dropped_and_the_next_says_so() -> None:
    sent: list[Event] = []
    bars = PrintBars("NDX-USD-PERP", "1s", 1000, sent.append, grace_ms=500, start_margin_ms=0)
    bars.start()
    bars.clock(10_500)
    bars.add(a_print(11_200, "100"))
    bars.stop()
    bars.add(a_print(11_300, "100"))
    bars.start()
    bars.clock(13_200)
    bars.add(a_print(13_900, "99"))  # in the bar running when they came back
    bars.add(a_print(14_100, "101"))
    bars.clock(15_500)
    [missing, bar] = sent
    assert isinstance(missing, Missing) and (missing.start_ms, missing.end_ms) == (11_000, 14_000)
    assert isinstance(bar, Bar) and (bar.start_ms, bar.after_gap) == (14_000, True)


def test_the_first_bar_after_trades_start_is_clear_of_the_start() -> None:
    sent: list[Event] = []
    bars = PrintBars("NDX-USD-PERP", "1s", 1000, sent.append, grace_ms=500)
    bars.start()
    bars.clock(10_900)  # a bid/ask stamped before Vest had the subscription
    bars.add(a_print(11_300, "100"))  # in bars that may have lost trades: skipped
    bars.add(a_print(12_500, "100"))
    bars.add(a_print(13_100, "101"))
    bars.clock(14_500)
    assert [(b.start_ms, b.open) for b in bars_of(sent)] == [(13_000, D("101"))]


def test_trades_that_restart_never_build_a_bar_already_sent() -> None:
    sent: list[Event] = []
    bars = PrintBars("NDX-USD-PERP", "1s", 1000, sent.append, grace_ms=500, start_margin_ms=0)
    bars.start()
    bars.clock(10_000)
    bars.add(a_print(11_100, "100"))
    bars.add(a_print(12_100, "100"))  # 11 000 sent
    bars.stop()  # someone clicks Book, and the Trades tab again
    bars.start()
    bars.add(a_print(10_500, "99"))  # still on its way from the first subscription
    bars.add(a_print(11_200, "99"))
    bars.add(a_print(12_200, "101"))
    bars.clock(13_500)
    assert [(b.start_ms, b.after_gap) for b in bars_of(sent)] == [(11_000, False), (12_000, True)]


# The stream, through the feed


def feed_with(prices: str, events: list[Event], now: list[float] | None = None, *, account: bool = False, history: bool = True) -> LiveFeed:
    clock = now or [1000.0]
    stream = PriceStream(setting(prices), NQ, events.append, history=history, clock=lambda: clock[0])
    return LiveFeed(TAB, NQ, clock=lambda: clock[0], emit=events.append, account=account, prices=stream)


def test_ticks_are_each_bid_ask_change_and_each_trade_once() -> None:
    events: list[Event] = []
    feed = feed_with("ticks", events)
    hear(feed, book_msg("27212.5", "27213.5"), PUBLIC)
    hear(feed, book_msg("27212.5", "27213.5"), PUBLIC)  # unchanged: nothing to tell
    hear(feed, book_msg("27212.75", "27213.5"), PUBLIC)
    hear(feed, TRADES_MSG, PUBLIC)
    hear(feed, TRADES_MSG, PUBLIC)  # sent again
    quotes = [e for e in events if isinstance(e, Quote)]
    prints = [e for e in events if isinstance(e, TapePrint)]
    assert [(q.bid, q.ask, q.mid) for q in quotes] == [(D("27212.5"), D("27213.5"), D("27213")), (D("27212.75"), D("27213.5"), D("27213.125"))]
    assert [(p.price, p.qty, p.side) for p in prints] == [(D("27411.25"), D("0.1195"), "buy"), (D("27409.75"), D("0.2299"), "sell")]
    assert "27411.25" in str(prints[0]) and "bid 27212.5" in str(quotes[0])


def test_other_markets_and_other_streams_are_not_mistaken_for_this_one() -> None:
    events: list[Event] = []
    feed = feed_with("ticks", events)
    hear(feed, {**TRADES_MSG, "channel": "GC-PERP@trades_batch"}, PUBLIC)
    hear(feed, {"channel": "NDX-USD-PERP@depth_1", "data": {"bids": [["1", "1"]], "asks": [["2", "1"]]}}, PUBLIC)
    assert events == []


def test_bars_from_the_chart_arrive_through_the_feed() -> None:
    events: list[Event] = []
    feed = feed_with("1m", events)
    hear(feed, chart_msg(0, 60_000), PUBLIC)
    hear(feed, chart_msg(60_000, 120_000, "100.5"), PUBLIC)
    hear(feed, {**chart_msg(60_000, 120_000), "channel": "NDX-USD-PERP@kline_5m"}, PUBLIC)  # another interval: not ours
    [bar] = bars_of(events)
    assert (bar.start_ms, bar.close, bar.source) == (60_000, D("100.5"), "chart")


def test_bars_from_trades_arrive_through_the_feed_on_vests_clock() -> None:
    events: list[Event] = []
    feed = feed_with("1s", events)
    sent(feed, "SUBSCRIBE", TRADES)
    hear(feed, {**book_msg(), "tsMs": 10_200}, PUBLIC)  # the first whole bar: 13 000, START_MARGIN_MS on
    hear(feed, trades_msg(("a", 13_100, "100", "1"), ("b", 13_500, "101", "1")), PUBLIC)
    hear(feed, trades_msg(("b", 13_500, "101", "1")), PUBLIC)  # sent again: counted once
    hear(feed, {**book_msg(), "tsMs": 14_999}, PUBLIC)
    assert bars_of(events) == []
    hear(feed, {"channel": "NDX-USD-PERP@ticker", "data": {}, "tsMs": 15_000}, PUBLIC)  # no trade since: other stamps, 1 s on
    [bar] = bars_of(events)
    assert (bar.start_ms, bar.high, bar.volume, bar.prints) == (13_000, D("101"), D("2"), 2)


def test_the_trades_own_stamps_finish_a_bar_at_once_with_every_trade_in_it() -> None:
    events: list[Event] = []
    feed = feed_with("1s", events)
    sent(feed, "SUBSCRIBE", TRADES)
    hear(feed, {**book_msg(), "tsMs": 10_200}, PUBLIC)
    hear(feed, trades_msg(("a", 13_100, "100", "1")), PUBLIC)
    hear(feed, {**book_msg(), "tsMs": 14_400}, PUBLIC)  # the bid/ask's stamps run ahead of trades: no closing on them yet
    hear(feed, trades_msg(("b", 13_950, "102", "1"), ts=14_050), PUBLIC)  # a batch stamped past the end, its trade inside
    [bar] = bars_of(events)
    assert (bar.start_ms, bar.close, bar.prints, bar.after_gap) == (13_000, D("102"), 2, False)


def test_trades_heard_without_a_subscribe_count_from_the_next_whole_bar() -> None:
    events: list[Event] = []
    feed = feed_with("1s", events)  # attached while the Trades tab already showed
    hear(feed, trades_msg(("a", 10_100, "100", "1")), PUBLIC)
    hear(feed, trades_msg(("b", 13_100, "101", "1")), PUBLIC)
    hear(feed, {**book_msg(), "tsMs": 15_000}, PUBLIC)
    assert [(b.start_ms, b.open) for b in bars_of(events)] == [(13_000, D("101"))]


def test_a_chart_stream_never_reads_trades_so_one_it_cannot_read_changes_nothing() -> None:
    events: list[Event] = []
    feed = feed_with("1m", events)
    hear(feed, {"channel": TRADES, "data": [{"id": "x"}]}, PUBLIC)
    hear(feed, chart_msg(0, 60_000), PUBLIC)
    hear(feed, chart_msg(60_000, 120_000), PUBLIC)
    assert feed.prices is not None and feed.prices.broken is None
    assert [b.start_ms for b in bars_of(events)] == [60_000]


def test_a_price_message_it_cannot_read_stops_the_stream_but_never_the_feed() -> None:
    r = Rig(prices="ticks")
    hear(r.feed, {"channel": TRADES, "data": [{"id": "x"}]}, PUBLIC)
    assert r.feed.broken is None and r.feed.problem() is None
    h = r.trader.health()
    assert (h.state, h.prices_state, h.prices_codes) == ("ready", "broken", ("prices_broken",))
    assert "can't read a NDX-USD-PERP@trades_batch" in str(h)
    assert any(isinstance(e, Note) and "price stream has stopped" in str(e) for e in r.events)
    hear(r.feed, TRADES_MSG, PUBLIC)
    assert not [e for e in r.events if isinstance(e, TapePrint)]


def test_a_failure_inside_the_stream_stops_the_stream_but_never_the_feed(monkeypatch: pytest.MonkeyPatch) -> None:
    r = Rig(prices="ticks")
    assert r.stream is not None

    def fails(*_a: object) -> None:
        raise ZeroDivisionError("bug")

    monkeypatch.setattr(r.stream, "book", fails)
    hear(r.feed, book_msg("27212.75", "27213.5"), PUBLIC)
    assert r.feed.broken is None and r.feed.book is not None and r.feed.book.bid == "27212.75"
    h = r.trader.health()
    assert (h.state, h.prices_codes) == ("ready", ("prices_broken",)) and "ZeroDivisionError" in str(h)


# Health


def test_trades_off_is_a_wait_only_for_a_setting_that_needs_them() -> None:
    for prices, codes in (("ticks", ("trades_off",)), ("1s", ("trades_off",)), ("5m", ("no_chart",))):
        r = Rig(prices=prices)
        sent(r.feed, "SUBSCRIBE", TRADES)
        sent(r.feed, "UNSUBSCRIBE", TRADES)
        h = r.trader.health()
        assert (h.state, h.prices_state, h.prices_codes) == ("ready", "waiting", codes), prices
        sent(r.feed, "SUBSCRIBE", TRADES)
        assert "trades_off" not in r.trader.health().prices_codes


def test_trades_never_heard_are_a_wait_too() -> None:
    r = Rig(prices="ticks")
    h = r.trader.health()
    assert (h.state, h.prices_codes) == ("ready", ("no_trades",)) and "is the page's Trades tab showing" in str(h)
    hear(r.feed, TRADES_MSG, PUBLIC)
    assert r.trader.health().prices_codes == ()
    assert Rig(prices="5m").trader.health().prices_codes == ("no_chart",)  # chart candles don't need trades


def test_connects_default_printer_leaves_out_each_tick(capsys: pytest.CaptureFixture[str]) -> None:
    from vestpy.prices.events import print_but_ticks

    print_but_ticks(Quote("NDX-USD-PERP", D("1"), D("1"), D("2"), D("1"), None))
    print_but_ticks(TapePrint("NDX-USD-PERP", "p", 0, D("1"), D("1"), "buy"))
    print_but_ticks(Note("kept"))
    print_but_ticks(Bar("NDX-USD-PERP", "1m", 0, 60_000, D("1"), D("1"), D("1"), D("1"), D("1"), "chart"))
    out = capsys.readouterr().out
    assert "kept" in out and "1m bar" in out and "bid" not in out and "print buy" not in out


def test_the_chart_on_another_interval_needs_you_once_the_page_has_settled() -> None:
    r = Rig(prices="5m")
    assert r.trader.health().prices_codes == ("no_chart",)
    hear(r.feed, {**CHART_MSG}, PUBLIC)  # the chart shows 1d
    assert r.trader.health().prices_codes == ("no_chart",)  # the page can take a few seconds to settle
    r.now += CHART_GRACE_S
    hear(r.feed, book_msg(), PUBLIC)
    h = r.trader.health()
    assert (h.state, h.prices_state, h.prices_codes) == ("ready", "broken", ("chart_interval",))
    assert "the chart shows 1d, not 5m" in str(h)
    hear(r.feed, chart_msg(0, 300_000, interval="5m", ms=300_000), PUBLIC)
    h = r.trader.health()
    assert (h.state, h.prices_state, str(h)) == ("ready", "ready", "ready")


def test_a_price_stream_problem_never_stops_an_entry() -> None:
    r = Rig(prices="5m")
    hear(r.feed, CHART_MSG, PUBLIC)
    r.now += CHART_GRACE_S
    hear(r.feed, book_msg(), PUBLIC)
    hear(r.feed, account_msg(2))
    assert r.trader.health().prices_codes == ("chart_interval",)
    r.form.on_submit = [PLACED, FILLED]
    assert r.buy().order.status == "filled"


def test_a_price_stream_in_trouble_never_hides_the_traders_own_waits() -> None:
    for spoil in ("chart", "unreadable"):
        r = Rig(prices="5m" if spoil == "chart" else "ticks")
        if spoil == "chart":
            hear(r.feed, CHART_MSG, PUBLIC)  # on 1D, as on 2026-12-04
            r.now += CHART_GRACE_S
        else:
            hear(r.feed, {"channel": TRADES, "data": [{"id": "x"}]}, PUBLIC)
        r.now += 46
        h = r.trader.health()
        assert (h.state, h.codes) == ("waiting", ("account_quiet", "book_stale")), spoil
        assert h.prices_state == "broken", spoil


def test_the_watch_tells_price_changes_held_like_any_wait() -> None:
    r = Rig(prices="1s")
    sent(r.feed, "SUBSCRIBE", TRADES)
    watch = HealthWatch(r.trader.health, r.emit, clock=lambda: r.now)
    watch.check()
    sent(r.feed, "UNSUBSCRIBE", TRADES)  # someone clicked Book
    watch.check()
    r.now += 5
    hear(r.feed, book_msg(), PUBLIC)
    hear(r.feed, account_msg(2))
    watch.check()
    sent(r.feed, "SUBSCRIBE", TRADES)
    watch.check()
    hear(r.feed, {"channel": TRADES, "data": [{"id": "x"}]}, PUBLIC)
    watch.check()
    assert [str(e) for e in r.events if isinstance(e, HealthChanged)] == [
        "health: ready",
        "health: ready; prices waiting (the page isn't sending trades (its Trades tab isn't showing))",
        "health: ready",
        "health: ready; prices broken (can't read a NDX-USD-PERP@trades_batch message (field 'side' is not text: None);"
        " the price stream has stopped)",
    ]


def test_the_trades_tab_is_never_touched_while_an_entry_works() -> None:
    r = Rig(prices="ticks")
    assert r.stream is not None
    calls: list[object] = []

    def show() -> bool:
        calls.append(r.trader.working)
        return False

    keeper = TradesTab(r.stream, show, r.emit, may_click=lambda: _may_show_trades(r.trader, r.feed), every_s=0)
    ticket = arm_stop(r)
    watch_trigger = r.page.idle

    def idle() -> None:  # as connect chains them
        watch_trigger()
        keeper.keep()

    r.page.idle = idle
    sent(r.feed, "SUBSCRIBE", TRADES)
    sent(r.feed, "UNSUBSCRIBE", TRADES)
    time.sleep(0.25)  # five of the page thread's idle steps
    assert calls == []
    r.trader.drop(ticket)
    assert r.form.until(lambda: bool(calls)) and calls[0] is None


def test_the_trades_tab_is_left_alone_while_the_page_reconnects() -> None:
    r = Rig(prices="ticks")
    assert _may_show_trades(r.trader, r.feed)
    account_socket(r, PRIVATE, opened=False)
    assert not _may_show_trades(r.trader, r.feed)  # the page subscribes trades again once back
    account_socket(r, "9.1", opened=True)
    reloads(r, FLAT)
    assert _may_show_trades(r.trader, r.feed)


def test_the_page_dropping_the_bid_ask_stops_entries_at_once_and_says_why() -> None:
    r = Rig()
    sent(r.feed, "SUBSCRIBE", BOOK)
    sent(r.feed, "UNSUBSCRIBE", BOOK)  # as on 2026-12-01 11:18, leaving the trade page
    h = r.trader.health()
    assert (h.state, h.codes) == ("broken", ("book_off",)) and "leaves the trade page" in h.why
    assert r.feed.book_off and r.feed.problem() is not None
    with pytest.raises(Exception, match="leaves the trade page"):
        r.buy()
    assert r.form.did == []
    sent(r.feed, "SUBSCRIBE", BOOK)  # back on the trade page
    assert r.trader.health().state == "ready" and not r.feed.book_off


def test_a_new_socket_without_the_bid_ask_is_not_off_until_the_page_says_so() -> None:
    r = Rig()
    sent(r.feed, "SUBSCRIBE", BOOK)
    r.feed.received({"method": "Network.webSocketClosed", "params": {"requestId": PUBLIC}})
    assert not r.feed.book_off  # the old price goes stale on its own: book_stale, two seconds on


# Prices only: no account


def test_prices_only_needs_no_account_and_survives_the_page_reconnecting() -> None:
    events: list[Event] = []
    feed = feed_with("ticks", events)
    assert "Page.reload" not in feed.commands
    for socket in ("3.1", "3.2"):
        feed.received({"method": "Network.webSocketCreated", "params": {"requestId": socket, "url": "wss://ws.hz.vestmarkets.com/ws/private"}})
        feed.received({"method": "Network.webSocketClosed", "params": {"requestId": socket}})
    hear(feed, book_msg(), PUBLIC)
    assert feed.broken is None and feed.problem() is None
    assert feed.vitals().reasons() == []


def test_the_trader_still_refreshes_and_watches_the_account() -> None:
    feed = feed_with("ticks", [], account=True)
    assert "Page.reload" in feed.commands
    assert [r.code for r in feed.vitals().reasons()] == ["no_account", "no_book"]


# The Trades tab


class Tab:
    def __init__(self, *, clicks: bool = True, fails: int = 0) -> None:
        self.clicks, self.fails, self.looks = clicks, fails, 0

    def show(self) -> bool:
        self.looks += 1
        if self.fails:
            self.fails -= 1
            raise TimeoutError("no tab")
        return self.clicks


def keeper_for(prices: str, tab: Tab, now: list[float], events: list[Event], *, may: list[bool] | None = None) -> tuple[TradesTab, Channels, PriceStream]:
    stream = PriceStream(setting(prices), NQ, events.append, clock=lambda: now[0])
    allowed = may or [True]
    keeper = TradesTab(stream, tab.show, events.append, may_click=lambda: allowed[0], every_s=5, clock=lambda: now[0])
    return keeper, Channels(), stream


def _set(ch: Channels, stream: PriceStream, method: str) -> None:
    ch.sent(PUBLIC, json.dumps({"method": method, "params": [TRADES]}))
    stream.channels(ch)


def test_the_trades_tab_is_shown_while_trades_are_not_known_on_at_most_every_few_seconds() -> None:
    now, tab = [0.0], Tab()
    events: list[Event] = []
    keeper, ch, stream = keeper_for("1s", tab, now, events)
    keeper.keep()
    assert tab.looks == 1 and "clicked the Trades tab" in str(events[-1])
    keeper.keep()
    now[0] = 4.9
    keeper.keep()
    assert tab.looks == 1
    _set(ch, stream, "SUBSCRIBE")
    now[0] = 100
    keeper.keep()
    assert tab.looks == 1  # trades are on
    _set(ch, stream, "UNSUBSCRIBE")  # someone clicked Book
    keeper.keep()
    assert tab.looks == 2


def test_the_trades_tab_is_left_alone_when_not_needed_or_not_allowed() -> None:
    now, tab = [0.0], Tab()
    events: list[Event] = []
    keeper, _, _ = keeper_for("5m", tab, now, events)
    keeper.keep()
    assert tab.looks == 0
    may = [False]
    keeper, _, _ = keeper_for("ticks", tab, now, events, may=may)
    keeper.keep()
    assert tab.looks == 0
    may[0] = True
    keeper.keep()
    assert tab.looks == 1


def test_a_trades_tab_that_cannot_be_shown_is_told_once_and_tried_again() -> None:
    now, tab = [0.0], Tab(fails=2, clicks=False)
    events: list[Event] = []
    keeper, _, _ = keeper_for("ticks", tab, now, events)
    for t in (0, 5, 10):
        now[0] = t
        keeper.keep()
    assert tab.looks == 3
    assert [str(e) for e in events] == [
        "prices: couldn't show the Trades tab (TimeoutError: no tab); trying again every 5 s",
        "prices: the Trades tab shows",
    ]


def test_a_bad_setting_is_refused_before_chrome_is_touched(monkeypatch: pytest.MonkeyPatch) -> None:
    from vestpy.trade import connect

    connect_module = importlib.import_module("vestpy.trade.connect")  # the package's `connect` is the function

    def touched(*_a: object) -> object:
        raise AssertionError("Chrome was asked")

    monkeypatch.setattr(connect_module, "list_targets", touched)
    with pytest.raises(ValueError, match="prices must be"):
        with connect(LIMITS, prices="soon"):
            pass


# History: the candles the chart loads with the page


def klines_body(*starts: int, ms: int = 60_000, close: str = "100.125", as_text: bool = False) -> str:
    """The chart's download as Vest sent it in 2026-11: amounts as JSON numbers (or text)."""
    def amount(x: str) -> object:
        return x if as_text else float(x)

    rows = [[s, amount("100"), amount("101"), amount("99"), amount(close), amount("5.5"), s + ms, 0, 0] for s in starts]
    return json.dumps({"data": rows, "rollAdjustment": -290.25})


class FakeChrome:
    """Stands in for the feed's own Chrome session: records what it is asked."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, dict[str, object] | None]] = []

    def send(self, method: str, params: dict[str, object] | None = None) -> int:
        self.asked.append((method, params))
        return 1000 + len(self.asked)

    def recv(self) -> dict[str, object] | None:
        return None

    def close(self) -> None: ...


def requested(request: str, url: str) -> dict[str, object]:
    return {"method": "Network.requestWillBeSent", "params": {"requestId": request, "request": {"url": url}}}


def finished(request: str) -> dict[str, object]:
    return {"method": "Network.loadingFinished", "params": {"requestId": request}}


def test_a_wanted_download_is_asked_of_chrome_once_it_finishes_and_handed_over_once() -> None:
    got: list[tuple[str | None, str | None]] = []
    downloads = Downloads(lambda url: True if url.endswith("/wanted") else None, lambda body, failed, _: got.append((body, failed)))
    chrome = FakeChrome()
    downloads.received(requested("r1", "https://x/wanted"), chrome)
    downloads.received(requested("r2", "https://x/other"), chrome)
    downloads.received(finished("r2"), chrome)
    assert chrome.asked == []  # nothing is asked until the wanted one has finished
    downloads.received(finished("r1"), chrome)
    assert chrome.asked == [("Network.getResponseBody", {"requestId": "r1"})]
    downloads.received({"id": 7, "result": {"body": "Chrome's answer to something else"}}, chrome)
    downloads.received({"id": 1001, "result": {"body": "the candles", "base64Encoded": False}}, chrome)
    downloads.received({"id": 1001, "result": {"body": "the candles again"}}, chrome)
    downloads.received(finished("r1"), chrome)  # no longer followed
    assert got == [("the candles", None)] and len(chrome.asked) == 1


def test_an_answer_that_isnt_2xx_is_told_as_failed_never_read_and_keeps_its_tag() -> None:
    got: list[tuple[str | None, str | None, str]] = []
    downloads = Downloads(lambda _url: "socket 9.2", lambda body, failed, tag: got.append((body, failed, tag)))
    chrome = FakeChrome()
    downloads.received(requested("r1", "https://x/v3/positions/opened"), chrome)
    downloads.received({"method": "Network.responseReceived", "params": {"requestId": "r1", "response": {"status": 401}}}, chrome)
    downloads.received(finished("r1"), chrome)
    assert got == [(None, "Vest answered 401", "socket 9.2")] and chrome.asked == []


@pytest.mark.parametrize(("ending", "why"), [
    ({"method": "Network.loadingFailed", "params": {"requestId": "r1", "errorText": "net::ERR_ABORTED"}},
     "the download failed: net::ERR_ABORTED"),
    ({"id": 1001, "error": {"message": "No resource with given identifier found"}},
     "Chrome didn't give it back (No resource with given identifier found)"),
    ({"id": 1001, "result": {"body": "AAAA", "base64Encoded": True}}, "Chrome didn't give it back (not as text)"),
])
def test_a_download_that_cannot_be_had_says_why_once(ending: dict[str, object], why: str) -> None:
    got: list[tuple[str | None, str | None]] = []
    downloads = Downloads(lambda _url: True, lambda body, failed, _: got.append((body, failed)))
    chrome = FakeChrome()
    downloads.received(requested("r1", "https://x/candles"), chrome)
    if "id" in ending:  # Chrome's answer: the download itself finished
        downloads.received(finished("r1"), chrome)
    downloads.received(ending, chrome)
    downloads.received(ending, chrome)
    assert got == [(None, why)]


def page_loads_candles(feed: LiveFeed, url: str, body: str | None, *, request: str = "r1", fails: bool = False) -> None:
    feed.received(requested(request, url))
    if fails:
        feed.received({"method": "Network.loadingFailed", "params": {"requestId": request, "errorText": "net::ERR_FAILED"}})
        return
    feed.received(finished(request))
    chrome = feed.session
    assert isinstance(chrome, FakeChrome)
    if chrome.asked and chrome.asked[-1] == ("Network.getResponseBody", {"requestId": request}):
        answer: dict[str, object] = {"body": body, "base64Encoded": False} if body is not None else {}
        feed.received({"id": 1000 + len(chrome.asked), "result": answer} if body is not None
                      else {"id": 1000 + len(chrome.asked), "error": {"message": "No resource with given identifier found"}})


KLINES_1M = "https://api-gateway.hz.vestmarkets.com/v2/klines?symbol=NDX-USD-PERP&interval=1m"


def chart_feed(prices: str, events: list[Event], *, history: bool = True) -> LiveFeed:
    feed = feed_with(prices, events, history=history)
    feed.session = FakeChrome()
    return feed


def test_the_candles_the_chart_loads_come_first_as_one_history() -> None:
    events: list[Event] = []
    feed = chart_feed("1m", events)
    page_loads_candles(feed, KLINES_1M, klines_body(0, 60_000, 120_000))
    [history] = [e for e in events if isinstance(e, History)]
    assert [(b.start_ms, b.end_ms) for b in history.bars] == [(0, 60_000), (60_000, 120_000)]  # 120 000 is forming
    first = history.bars[0]
    assert (first.open, first.close, first.volume, first.source, first.roll_adjustment) == (D("100"), D("100.125"), D("5.5"), "chart", D("-290.25"))
    assert "1m history: 2 bars" in str(history)
    hear(feed, chart_msg(60_000, 120_000), PUBLIC)  # live: 120 000 forming
    hear(feed, chart_msg(120_000, 180_000), PUBLIC)
    assert [(b.start_ms, b.after_gap) for b in bars_of(events)] == [(120_000, False)]  # straight on from the history


def test_a_candle_that_finished_while_the_page_loaded_is_sent_at_once() -> None:
    events: list[Event] = []
    feed = chart_feed("1m", events)
    page_loads_candles(feed, KLINES_1M, klines_body(0, 60_000))  # history ends at 60 000
    hear(feed, chart_msg(60_000, 120_000), PUBLIC)  # by the first live message, 60 000 has finished too
    assert [(b.start_ms, b.after_gap) for b in bars_of(events)] == [(60_000, False)]


def test_live_bars_that_do_not_follow_the_history_say_so() -> None:
    events: list[Event] = []
    feed = chart_feed("1m", events)
    page_loads_candles(feed, KLINES_1M, klines_body(0, 60_000))
    hear(feed, chart_msg(120_000, 180_000), PUBLIC)  # 60 000 went by unheard
    hear(feed, chart_msg(180_000, 240_000), PUBLIC)
    assert [(b.start_ms, b.after_gap) for b in bars_of(events)] == [(180_000, True)]


def test_a_candle_the_history_already_gave_is_never_sent_again() -> None:
    """In connect, messages from the page before its reload can set what is forming."""
    events: list[Event] = []
    feed = chart_feed("1m", events)
    hear(feed, chart_msg(0, 60_000), PUBLIC)  # the page before the reload: 60 000 forming
    page_loads_candles(feed, KLINES_1M, klines_body(0, 60_000, 120_000))  # reloaded after the boundary
    hear(feed, chart_msg(60_000, 120_000), PUBLIC)  # the reloaded page's first message
    hear(feed, chart_msg(120_000, 180_000), PUBLIC)
    [history] = [e for e in events if isinstance(e, History)]
    assert [b.start_ms for b in history.bars] == [0, 60_000]
    assert [(b.start_ms, b.after_gap) for b in bars_of(events)] == [(120_000, False)]


def test_history_that_comes_after_a_live_bar_stops_short_of_it() -> None:
    events: list[Event] = []
    feed = chart_feed("1m", events)
    hear(feed, chart_msg(60_000, 120_000), PUBLIC)
    hear(feed, chart_msg(120_000, 180_000), PUBLIC)  # live 120 000 sent
    page_loads_candles(feed, KLINES_1M, klines_body(0, 60_000, 120_000, 180_000))
    [history] = [e for e in events if isinstance(e, History)]
    assert [b.start_ms for b in history.bars] == [0, 60_000]


@pytest.mark.parametrize("url", [
    "https://api-gateway.hz.vestmarkets.com/v2/klines?symbol=NDX-USD-PERP&interval=5m",
    "https://api-gateway.hz.vestmarkets.com/v2/klines?symbol=GC-PERP&interval=1m",
    "https://api-gateway.hz.vestmarkets.com/v2/klines/history?symbol=NDX-USD-PERP&interval=1m&endTime=60000",
    "https://api-gateway.hz.vestmarkets.com/v3/ticker/24hr",
])
def test_other_downloads_are_left_alone(url: str) -> None:
    events: list[Event] = []
    feed = chart_feed("1m", events)
    page_loads_candles(feed, url, klines_body(0))
    chrome = feed.session
    assert isinstance(chrome, FakeChrome) and chrome.asked == [] and events == []


def test_history_comes_once_and_never_for_bars_built_from_trades() -> None:
    events: list[Event] = []
    feed = chart_feed("1m", events)
    page_loads_candles(feed, KLINES_1M, klines_body(0, 60_000))
    page_loads_candles(feed, KLINES_1M, klines_body(0, 60_000, 120_000), request="r2")  # the page reloading
    assert len([e for e in events if isinstance(e, History)]) == 1
    events.clear()
    feed = chart_feed("1s", events)
    page_loads_candles(feed, KLINES_1M.replace("1m", "1s"), klines_body(0, ms=1000))
    assert events == []


@pytest.mark.parametrize(("body", "fails", "why"), [
    (None, False, "Chrome didn't give it back (No resource with given identifier found)"),
    (None, True, "the download failed: net::ERR_FAILED"),
    ("not json", False, "couldn't read the chart's candles"),
    (klines_body(0, ms=30_000), False, "spans 30000 ms, not 60000"),
])
def test_history_that_cannot_be_read_is_told_and_the_stream_goes_on(body: str | None, fails: bool, why: str) -> None:
    events: list[Event] = []
    feed = chart_feed("1m", events)
    page_loads_candles(feed, KLINES_1M, body, fails=fails)
    [note] = [str(e) for e in events]
    assert note.startswith("prices: no history") and why in note
    hear(feed, chart_msg(0, 60_000), PUBLIC)
    hear(feed, chart_msg(60_000, 120_000), PUBLIC)
    assert len(bars_of(events)) == 1 and feed.prices is not None and feed.prices.broken is None


def test_candle_downloads_are_read_exactly_as_numbers_or_text() -> None:
    for as_text in (False, True):
        candles, roll = parse_kline_rows(json.loads(klines_body(0, close="26931.125", as_text=as_text), parse_float=D), 60_000)
        assert (candles[0].close, candles[0].volume, roll) == (D("26931.125"), D("5.5"), D("-290.25"))
    bads: list[dict[str, object]] = [{"data": [[0, "1", "1", "1", "1", "1"]]}, {"data": [[0, True, "1", "1", "1", "1", 60_000]]}, {"rows": []}]
    for bad in bads:
        with pytest.raises(UnexpectedShape):
            parse_kline_rows(bad, 60_000)


def test_a_feed_without_the_account_reloads_only_when_told() -> None:
    assert "Page.reload" in LiveFeed(TAB, NQ, account=False, reload=True).commands
    assert "Page.reload" not in LiveFeed(TAB, NQ, account=False).commands


def test_no_history_asked_for_means_none_comes_even_when_the_page_loads_candles_later() -> None:
    events: list[Event] = []
    feed = chart_feed("1m", events, history=False)
    hear(feed, chart_msg(0, 60_000), PUBLIC)
    hear(feed, chart_msg(60_000, 120_000), PUBLIC)  # live 60 000 sent
    page_loads_candles(feed, KLINES_1M, klines_body(0, 60_000, 120_000))  # the chart switched away and back
    chrome = feed.session
    assert isinstance(chrome, FakeChrome) and chrome.asked == []  # Chrome isn't even asked
    assert [(type(e).__name__, getattr(e, "start_ms", None)) for e in events] == [("Bar", 60_000)]


def listed_nq(_target: Target, _name: str) -> Market:
    return NQ


@pytest.mark.parametrize("history", [True, False])
def test_watch_refreshes_the_tab_again_exactly_when_its_stream_waits_for_history(monkeypatch: pytest.MonkeyPatch, history: bool) -> None:
    from vestpy.prices import watch

    def one_tab(_port: int) -> list[Target]:
        return [TAB]

    def attach_nothing(_feed: LiveFeed) -> None: ...

    watch_module = importlib.import_module("vestpy.prices.watch")  # the package's `watch` is the function
    monkeypatch.setattr(watch_module, "list_targets", one_tab)
    monkeypatch.setattr(watch_module, "look_up", listed_nq)
    monkeypatch.setattr(LiveFeed, "start", attach_nothing)
    events: list[Event] = []
    with watch("1m", history=history, on_event=events.append) as watching:
        assert ("Page.reload" in watching.feed.commands) is history
        assert watching.stream.history_done is not history
    assert any("reloaded the tab" in str(e) for e in events) is history


@pytest.mark.parametrize(("prices", "history"), [("ticks", False), ("1m", True)])
def test_watch_refuses_rather_than_refresh_a_tab_a_trader_holds(monkeypatch: pytest.MonkeyPatch, prices: str, history: bool) -> None:
    from vestpy.prices import watch

    def two_tabs(_port: int) -> list[Target]:
        return [TAB, Target("tab2", "https://next.vestmarkets.com/trade/BTC-PERP", "BTC", "ws://127.0.0.1:9222/y")]

    def refresh(_target: Target, _name: str) -> NoReturn:
        raise AssertionError("the tab was refreshed")

    watch_module = importlib.import_module("vestpy.prices.watch")
    monkeypatch.setattr(watch_module, "list_targets", two_tabs)
    monkeypatch.setattr(watch_module, "look_up", refresh)
    with TabHold(9222, "NAS100-PERP"):
        with pytest.raises(Refused, match=r"a trader \(pid \d+\) is connected to this tab"):
            with watch(prices, history=history, on_event=lambda _event: None):
                pass
        with pytest.raises(AssertionError, match="the tab was refreshed"):  # another market's tab is free
            with watch(prices, history=history, market="BTC-PERP", on_event=lambda _event: None):
                pass


def test_nothing_touches_the_page_once_playwright_has_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    """The page thread runs one idle step after the job that stops Playwright."""
    from vestpy.prices import watch

    stopped = threading.Event()
    late: list[str] = []

    class Form:
        def show_trades(self) -> bool:
            if stopped.is_set():
                late.append("show_trades after Playwright stopped")
            return False  # the tab shows, but no trade has come: the keeper keeps looking

    def fake_playwright(_port: int, cleanup: ExitStack) -> None:
        cleanup.callback(stopped.set)

    def fake_form(_link: object, _url: str) -> Form:
        return Form()

    def one_tab(_port: int) -> list[Target]:
        return [TAB]

    def attach_nothing(_feed: LiveFeed) -> None: ...

    watch_module = importlib.import_module("vestpy.prices.watch")
    monkeypatch.setattr(watch_module, "list_targets", one_tab)
    monkeypatch.setattr(watch_module, "look_up", listed_nq)
    monkeypatch.setattr(watch_module, "PageLink", fake_playwright)
    monkeypatch.setattr(watch_module, "open_form", fake_form)
    monkeypatch.setattr(watch_module, "TradesTab", functools.partial(TradesTab, every_s=0))  # a look every step
    monkeypatch.setattr(LiveFeed, "start", attach_nothing)
    events: list[Event] = []
    with watch("ticks", on_event=events.append):
        time.sleep(0.15)
    assert stopped.is_set() and late == []
    assert not any("couldn't show the Trades tab" in str(e) for e in events)


def test_a_listener_is_used_even_when_it_is_falsy(monkeypatch: pytest.MonkeyPatch) -> None:
    from vestpy.trade import connect

    class Recorder(list[Event]):
        def __call__(self, event: Event) -> None:
            self.append(event)

    connect_module = importlib.import_module("vestpy.trade.connect")
    heard: list[object] = []

    def emitter(listener: object) -> object:
        heard.append(listener)
        raise RuntimeError("stop here")

    monkeypatch.setattr(connect_module, "Emitter", emitter)
    recorder = Recorder()
    assert not recorder
    with pytest.raises(RuntimeError, match="stop here"):
        with connect(LIMITS, on_event=recorder):
            pass
    assert heard == [recorder] and heard[0] is recorder


# Prices only: what `watch` hands back


def _watching(prices: str, events: list[Event]) -> Watching:
    stream = PriceStream(setting(prices), NQ, events.append)
    return Watching(stream, LiveFeed(TAB, NQ, account=False, prices=stream), None, NQ)


def test_watch_asks_for_no_history_unless_told() -> None:
    assert inspect.signature(watch).parameters["history"].default is False


def test_a_stream_that_stopped_for_good_has_ended() -> None:
    events: list[Event] = []
    w = _watching("ticks", events)
    assert w.ended() is None
    hear(w.feed, {"channel": TRADES, "data": [{"id": "x"}]}, PUBLIC)
    assert w.ended() is not None and "price stream has stopped" in (w.ended() or "")


def test_under_watch_the_streams_reasons_are_in_prices_too_and_told_once() -> None:
    events: list[Event] = []
    w = _watching("ticks", events)
    hear(w.feed, book_msg(), PUBLIC)
    hear(w.feed, {"channel": TRADES, "data": [{"id": "x"}]}, PUBLIC)
    h = w.health()
    assert (h.state, h.prices_state, h.codes, h.prices_codes) == ("broken", "broken", ("prices_broken",), ("prices_broken",))
    assert str(h).count("can't read") == 1


# The chart's candles beside ticks


def ticks_and_chart(events: list[Event], now: list[float] | None = None, *, history: bool = True) -> LiveFeed:
    clock = now or [1000.0]
    stream = PriceStream(setting("ticks"), NQ, events.append, history=history, clock=lambda: clock[0], chart=setting("1m"))
    feed = LiveFeed(TAB, NQ, clock=lambda: clock[0], emit=events.append, account=False, prices=stream)
    feed.session = FakeChrome()
    return feed


def test_the_charts_candles_come_beside_ticks_from_the_same_messages() -> None:
    events: list[Event] = []
    feed = ticks_and_chart(events)
    assert str(feed.prices) == "every bid/ask change and every trade, and 1m bars from Vest's chart"
    page_loads_candles(feed, KLINES_1M, klines_body(0, 60_000, 120_000))
    hear(feed, book_msg("27212.5", "27213.5"), PUBLIC)
    hear(feed, TRADES_MSG, PUBLIC)
    hear(feed, chart_msg(60_000, 120_000), PUBLIC)
    hear(feed, chart_msg(120_000, 180_000, "100.5"), PUBLIC)
    hear(feed, {**chart_msg(120_000, 180_000), "channel": "NDX-USD-PERP@kline_5m"}, PUBLIC)  # not ours
    [history] = [e for e in events if isinstance(e, History)]
    assert [b.start_ms for b in history.bars] == [0, 60_000]
    assert [(b.start_ms, b.close, b.after_gap) for b in bars_of(events)] == [(120_000, D("100.5"), False)]
    assert [q.mid for q in events if isinstance(q, Quote)] == [D("27213")]
    assert len([p for p in events if isinstance(p, TapePrint)]) == 2


def test_beside_ticks_the_history_is_waited_for_only_when_asked() -> None:
    events: list[Event] = []
    feed = ticks_and_chart(events)
    assert feed.prices is not None and not feed.prices.history_done
    page_loads_candles(feed, KLINES_1M, klines_body(0, 60_000))
    assert feed.prices.history_done
    later = ticks_and_chart(events, history=False)
    assert later.prices is not None and later.prices.history_done
    assert PriceStream(setting("ticks"), NQ, events.append).history_done  # no chart, nothing to wait for


def test_beside_ticks_each_needs_its_own_channel() -> None:
    events: list[Event] = []
    now = [1000.0]
    feed = ticks_and_chart(events, now)
    assert [r.code for r in feed.vitals().prices] == ["no_trades", "no_chart"]
    sent(feed, "SUBSCRIBE", TRADES, "NDX-USD-PERP@kline_1m")
    assert feed.vitals().prices == ()
    sent(feed, "UNSUBSCRIBE", "NDX-USD-PERP@kline_1m")
    sent(feed, "SUBSCRIBE", "NDX-USD-PERP@kline_5m")
    now[0] += CHART_GRACE_S
    [reason] = feed.vitals().prices
    assert (reason.code, reason.words) == ("chart_interval", "the chart shows 5m, not 1m: set it to 1m on the page")


@pytest.mark.parametrize(("prices", "chart", "chosen", "extra"), [
    ("ticks", None, "ticks", None), ("ticks", "1m", "ticks", "1m"), ("1s", "5m", "1s", "5m"), (None, "1m", "1m", None),
    (None, None, None, None), ("1m", None, "1m", None),
])
def test_prices_and_the_chart_beside_them_are_read_together(prices: str | None, chart: str | None, chosen: str | None, extra: str | None) -> None:
    from vestpy.prices.stream import settings

    got = settings(prices, chart)
    assert got == (None if chosen is None else setting(chosen), None if extra is None else setting(extra))


@pytest.mark.parametrize(("prices", "chart", "why"), [
    ("ticks", "1s", "chart must be one of the chart's intervals"),
    ("ticks", "ticks", "chart must be one of the chart's intervals"),
    ("5m", "1m", "prices is the chart's 5m already"),
])
def test_a_chart_that_cannot_be_beside_the_prices_is_refused(prices: str, chart: str, why: str) -> None:
    from vestpy.prices.stream import settings

    with pytest.raises(ValueError, match=why):
        settings(prices, chart)


def test_a_stream_refuses_a_second_chart() -> None:
    with pytest.raises(ValueError, match="beside ticks or bars built from trades"):
        PriceStream(setting("5m"), NQ, lambda _e: None, chart=setting("1m"))


def test_connect_and_watch_refuse_a_bad_chart_before_touching_anything(monkeypatch: pytest.MonkeyPatch) -> None:
    from vestpy.prices import watch
    from vestpy.trade import connect

    def touched(_port: int) -> NoReturn:
        raise AssertionError("the page was touched")

    monkeypatch.setattr(importlib.import_module("vestpy.trade.connect"), "list_targets", touched)
    monkeypatch.setattr(importlib.import_module("vestpy.prices.watch"), "list_targets", touched)
    with pytest.raises(ValueError, match="chart must be one of"):
        with connect(LIMITS, prices="ticks", chart="1s", on_event=lambda _event: None):
            pass
    with pytest.raises(ValueError, match="chart must be one of"):
        with watch("ticks", chart="1s", on_event=lambda _event: None):
            pass


def test_a_chart_message_it_cannot_read_stops_the_candles_beside_ticks_and_nothing_else() -> None:
    events: list[Event] = []
    feed = ticks_and_chart(events)
    hear(feed, chart_msg(0, 60_000), PUBLIC)
    hear(feed, {"channel": "NDX-USD-PERP@kline_1m", "data": {"previous": [1, 2]}, "tsMs": 70_000}, PUBLIC)
    hear(feed, chart_msg(60_000, 120_000), PUBLIC)  # readable again: the candles stay stopped
    hear(feed, book_msg("27212.5", "27213.5"), PUBLIC)
    hear(feed, TRADES_MSG, PUBLIC)
    stream = feed.prices
    assert stream is not None and stream.broken is None and stream.chart_broken is not None
    assert bars_of(events) == []
    assert [q.mid for q in events if isinstance(q, Quote)] == [D("27213")]
    assert len([p for p in events if isinstance(p, TapePrint)]) == 2
    assert [r.code for r in feed.vitals().prices] == ["chart_broken"]  # trades heard: they are on
    assert any(isinstance(e, Note) and "the chart's candles have stopped" in str(e) for e in events)
    page_loads_candles(feed, KLINES_1M, klines_body(0, 60_000))
    assert not [e for e in events if isinstance(e, History)]


def test_a_failure_inside_the_chart_beside_ticks_stops_the_candles_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[Event] = []
    feed = ticks_and_chart(events)

    def fails(*_a: object) -> None:
        raise ZeroDivisionError("bug")

    monkeypatch.setattr(ChartBars, "update", fails)
    hear(feed, chart_msg(0, 60_000), PUBLIC)
    hear(feed, book_msg("27212.5", "27213.5"), PUBLIC)
    stream = feed.prices
    assert stream is not None and stream.broken is None
    assert stream.chart_broken is not None and "ZeroDivisionError: bug" in stream.chart_broken
    assert [q.mid for q in events if isinstance(q, Quote)] == [D("27213")]

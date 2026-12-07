"""Prices across the page reconnecting: chart candles filled from the chart's download, and what
can't be had told as Missing."""

from __future__ import annotations

import json
import threading
from decimal import Decimal
from typing import Any

import pytest
from rig import CLOSED, FILLED, PLACED, PRIVATE, TAB, Rig, arm_stop, book_msg, hear
from test_prices import (
    BOOK,
    KLINES_1M,
    PUBLIC,
    TRADES,
    FakeChrome,
    bars_of,
    chart_msg,
    feed_with,
    klines_body,
    page_loads_candles,
    sent,
    trades_msg,
)
from test_reconnect import FLAT, reloads, socket

from vestpy.markets import NQ
from vestpy.messages import parse_kline, parse_kline_rows
from vestpy.prices import Bar, Filled, Missing, PriceStream, TapePrint, setting
from vestpy.prices.bars import SHORT_DOWNLOAD, ChartBars
from vestpy.prices.keeper import ChartRefresh
from vestpy.prices.stream import FILL_WAIT_S, REFRESH_AFTER_S
from vestpy.trade.connect import _in_use, _refresh  # pyright: ignore[reportPrivateUsage]
from vestpy.trade.events import Event, Note
from vestpy.trade.feed import LiveFeed
from vestpy.trade.form import FormError

D = Decimal
KLINE = "NDX-USD-PERP@kline_1m"
BACK = "53.2"  # the public socket the page opens when it reconnects


def kinds(events: list[Event]) -> list[tuple[str, int | None]]:
    return [(type(e).__name__, getattr(e, "start_ms", None)) for e in events if not isinstance(e, Note)]


# Chart candles, one message at a time


class Chart:
    def __init__(self) -> None:
        self.sent: list[Event] = []
        self.bars = ChartBars("NDX-USD-PERP", "1m", self.sent.append)

    def update(self, previous: int, current: int) -> None:
        self.bars.update(parse_kline(chart_msg(previous, current), 60_000))

    def download(self, *starts: int) -> None:
        candles, roll = parse_kline_rows(json.loads(klines_body(*starts), parse_float=D), 60_000)
        self.bars.fill(candles, roll)


def dropped() -> Chart:
    """60 000 sent, then the channel off while 120 000 and 180 000 finish, and back with 240 000."""
    c = Chart()
    c.update(0, 60_000)
    c.update(60_000, 120_000)
    c.bars.went_off()
    c.update(240_000, 300_000)
    return c


def test_candles_after_a_hole_wait_for_the_download_and_everything_goes_out_in_order() -> None:
    c = dropped()
    c.update(300_000, 360_000)  # held too: behind the hole
    assert kinds(c.sent) == [("Bar", 60_000)] and c.bars.holding
    c.download(*range(0, 420_000, 60_000))  # the page's next load: 360 000 forming
    c.update(360_000, 420_000)
    [_, filled, live] = c.sent
    assert isinstance(filled, Filled) and [b.start_ms for b in filled.bars] == [120_000, 180_000, 240_000, 300_000]
    assert {b.close for b in filled.bars} == {D("100.125")}  # the download's own candles
    assert isinstance(live, Bar) and (live.start_ms, live.after_gap) == (360_000, False)
    assert not c.bars.holding and not c.bars.wants_candles()


def test_a_download_before_the_channel_is_back_fills_and_the_live_candles_follow_on() -> None:
    c = Chart()
    c.update(0, 60_000)
    c.update(60_000, 120_000)
    c.bars.went_off()
    c.download(0, 60_000, 120_000, 180_000, 240_000)  # the page can load its candles before the channel is back
    c.update(240_000, 300_000)
    assert kinds(c.sent) == [("Bar", 60_000), ("Filled", None), ("Bar", 240_000)]
    assert [b.after_gap for b in bars_of(c.sent)] == [False, False]


def test_held_candles_given_up_on_go_out_with_each_hole_told() -> None:
    c = dropped()
    c.update(300_000, 360_000)
    c.bars.went_off()
    c.update(480_000, 540_000)  # another hole while held
    c.bars.give_up("no download")
    assert kinds(c.sent) == [("Bar", 60_000), ("Missing", 120_000), ("Bar", 240_000), ("Bar", 300_000), ("Missing", 360_000), ("Bar", 480_000)]
    assert [(m.start_ms, m.end_ms, m.why) for m in c.sent if isinstance(m, Missing)] == [
        (120_000, 240_000, "no download"), (360_000, 480_000, "no download")]
    assert [b.after_gap for b in bars_of(c.sent)] == [False, True, False, True]


def test_a_download_that_doesnt_reach_back_fills_what_it_has_and_tells_the_rest() -> None:
    c = dropped()
    c.download(*range(180_000, 360_000, 60_000))  # from 180 000: 120 000 is beyond it
    [_, missing, filled] = c.sent
    assert isinstance(missing, Missing) and (missing.start_ms, missing.end_ms, missing.why) == (120_000, 180_000, SHORT_DOWNLOAD)
    assert isinstance(filled, Filled) and [(b.start_ms, b.after_gap) for b in filled.bars] == [(180_000, True), (240_000, False)]


def test_a_download_with_nothing_missed_changes_nothing() -> None:
    c = Chart()
    c.update(0, 60_000)
    c.update(60_000, 120_000)
    c.download(0, 60_000, 120_000)  # the channel never went off
    c.update(180_000, 240_000)  # a hole all the same: only marked
    assert kinds(c.sent) == [("Bar", 60_000), ("Bar", 180_000)] and bars_of(c.sent)[-1].after_gap


# Through the feed: the page's public socket replaced


HOWS = ["closed first", "subscribed first", "reloaded"]


def replace_socket(feed: LiveFeed, how: str, *channels: str) -> None:
    """The page swaps its public socket for BACK and subscribes `channels` there: after Chrome
    reports the old one closed, before it does, or by reloading, when Chrome never does."""
    closed: dict[str, object] = {"method": "Network.webSocketClosed", "params": {"requestId": PUBLIC}}
    if how == "closed first":
        feed.received(closed)
        sent(feed, "SUBSCRIBE", *channels, socket=BACK)
    elif how == "subscribed first":
        sent(feed, "SUBSCRIBE", *channels, socket=BACK)
        feed.received(closed)
    else:
        feed.received({"method": "Page.frameNavigated", "params": {"frame": {"id": "main", "url": TAB.url}}})
        sent(feed, "SUBSCRIBE", *channels, socket=BACK)


def reconnected(
    events: list[Event], *, refreshes: bool = False, now: list[float] | None = None, how: str = "closed first"
) -> LiveFeed:
    """A 1m stream with its history (0) and a live bar (60 000); then the page's public socket
    is replaced while 120 000 and 180 000 finish, and comes back with 240 000 finished."""
    clock = now or [1000.0]
    stream = PriceStream(setting("1m"), NQ, events.append, clock=lambda: clock[0], refreshes=refreshes)
    feed = LiveFeed(TAB, NQ, clock=lambda: clock[0], emit=events.append, account=False, prices=stream)
    feed.session = FakeChrome()
    sent(feed, "SUBSCRIBE", KLINE)
    page_loads_candles(feed, KLINES_1M, klines_body(0, 60_000))
    hear(feed, chart_msg(60_000, 120_000), PUBLIC)
    replace_socket(feed, how, KLINE)
    hear(feed, chart_msg(240_000, 300_000), BACK)
    return feed


def wait(feed: LiveFeed, now: list[float], s: float) -> None:
    now[0] += s
    feed.idle(FakeChrome())


@pytest.mark.parametrize("how", HOWS)
def test_the_pages_own_candle_download_after_a_reconnect_fills_the_hole(how: str) -> None:
    events: list[Event] = []
    feed = reconnected(events, how=how)
    assert [r.code for r in feed.vitals().prices] == ["filling"]
    page_loads_candles(feed, KLINES_1M, klines_body(*range(0, 360_000, 60_000)), request="r2")
    hear(feed, chart_msg(300_000, 360_000), BACK)
    assert kinds(events) == [("History", None), ("Bar", 60_000), ("Filled", None), ("Bar", 300_000)]
    [filled] = [e for e in events if isinstance(e, Filled)]
    assert [b.start_ms for b in filled.bars] == [120_000, 180_000, 240_000]
    assert "1m candles" in str(filled) and "filled from the chart's download: 3 bars" in str(filled)
    assert feed.vitals().prices == ()


def test_without_a_refresher_the_held_candles_go_out_soon_and_the_hole_is_told() -> None:
    events: list[Event] = []
    now = [1000.0]
    feed = reconnected(events, now=now)
    wait(feed, now, REFRESH_AFTER_S - 0.1)
    assert kinds(events)[-1] == ("Bar", 60_000)
    wait(feed, now, 0.1)
    assert kinds(events)[-2:] == [("Missing", 120_000), ("Bar", 240_000)]
    [missing] = [e for e in events if isinstance(e, Missing)]
    assert missing.end_ms == 240_000 and "weren't loaded again within 5 s" in missing.why
    assert bars_of(events)[-1].after_gap and feed.vitals().prices == ()


def test_with_a_refresher_a_refresh_is_wanted_once_per_hole_and_the_wait_is_longer() -> None:
    events: list[Event] = []
    now = [1000.0]
    feed = reconnected(events, refreshes=True, now=now)
    stream = feed.prices
    assert stream is not None and not stream.wants_refresh()  # the page may load them by itself
    wait(feed, now, REFRESH_AFTER_S)
    assert stream.wants_refresh()
    stream.refreshing()
    assert not stream.wants_refresh()
    wait(feed, now, FILL_WAIT_S - REFRESH_AFTER_S - 0.1)
    assert not any(isinstance(e, Missing) for e in events)
    wait(feed, now, 0.1)
    assert kinds(events)[-2:] == [("Missing", 120_000), ("Bar", 240_000)]
    feed.received({"method": "Network.webSocketClosed", "params": {"requestId": BACK}})  # another drop
    sent(feed, "SUBSCRIBE", KLINE, socket="53.3")
    hear(feed, chart_msg(480_000, 540_000), "53.3")
    wait(feed, now, REFRESH_AFTER_S)
    assert stream.wants_refresh()


def test_a_download_that_cant_be_read_leaves_the_candles_waiting() -> None:
    events: list[Event] = []
    feed = reconnected(events, refreshes=True)
    page_loads_candles(feed, KLINES_1M, "not json", request="r2")
    assert "prices: missed candles not filled, couldn't read the chart's candles" in str(events[-1])
    assert [r.code for r in feed.vitals().prices] == ["filling"]


@pytest.mark.parametrize("how", HOWS)
def test_ticks_missed_while_trades_were_off_are_told_at_the_first_trade_back(how: str) -> None:
    events: list[Event] = []
    feed = feed_with("ticks", events)
    sent(feed, "SUBSCRIBE", TRADES, BOOK)
    hear(feed, {**book_msg(), "tsMs": 5_000}, PUBLIC)
    replace_socket(feed, how, TRADES, BOOK)
    hear(feed, trades_msg(("t1", 8_000, "27213", "0.1")), BACK)
    hear(feed, {**book_msg("27213", "27214"), "tsMs": 9_000}, BACK)
    hear(feed, trades_msg(("t2", 9_500, "27214", "0.1")), BACK)
    missing = [e for e in events if isinstance(e, Missing)]
    assert [(m.interval, m.start_ms, m.end_ms) for m in missing] == [("ticks", 5_000, 8_000)]
    prints = [e for e in events if isinstance(e, TapePrint)]
    assert [t.time_ms for t in prints] == [8_000, 9_500] and events.index(missing[0]) < events.index(prints[0])


@pytest.mark.parametrize("how", HOWS)
def test_bars_from_trades_missed_while_the_page_reconnected_are_told(how: str) -> None:
    events: list[Event] = []
    feed = feed_with("1s", events)
    sent(feed, "SUBSCRIBE", TRADES)
    hear(feed, trades_msg(("a", 10_000, "100", "1")), PUBLIC)  # the first whole bar: 13 000
    hear(feed, trades_msg(("b", 13_100, "100", "1")), PUBLIC)
    hear(feed, trades_msg(("c", 14_200, "101", "1")), PUBLIC)  # 13 000 sent, 14 000 being built
    replace_socket(feed, how, TRADES)
    hear(feed, trades_msg(("d", 30_000, "102", "1")), BACK)  # back: the first whole bar is 33 000
    [missing] = [e for e in events if isinstance(e, Missing)]
    assert (missing.interval, missing.start_ms, missing.end_ms) == ("1s", 14_000, 33_000)
    assert "Vest keeps none" in str(missing)
    assert [(b.start_ms, b.after_gap) for b in bars_of(events)] == [(13_000, False)]  # 14 000 never sent as whole


def test_after_a_reload_trades_count_as_off_until_the_new_page_subscribes_them() -> None:
    events: list[Event] = []
    feed = feed_with("1s", events)
    stream = feed.prices
    assert stream is not None
    sent(feed, "SUBSCRIBE", TRADES)
    feed.received({"method": "Page.frameNavigated", "params": {"frame": {"id": "ad", "parentId": "main", "url": "https://x"}}})
    assert stream.trades_on()  # a frame inside the page isn't a reload
    feed.received({"method": "Page.frameNavigated", "params": {"frame": {"id": "main", "url": TAB.url}}})
    assert not stream.trades_on() and "no_trades" in [r.code for r in stream.reasons()]  # so the Trades tab gets clicked


# The refresh


def keeper_for(events: list[Event], now: list[float], refresh: Any, may: list[bool]) -> ChartRefresh:
    feed = reconnected(events, refreshes=True, now=now)
    assert feed.prices is not None
    return ChartRefresh(feed.prices, refresh, events.append, may_refresh=lambda: may[0])


def test_the_tab_is_refreshed_once_a_hole_has_waited_and_only_when_allowed() -> None:
    events: list[Event] = []
    now, may, refreshed = [1000.0], [False], [0]

    def refresh() -> None:
        refreshed[0] += 1

    keeper = keeper_for(events, now, refresh, may)
    keeper.keep()
    now[0] += REFRESH_AFTER_S
    keeper.keep()
    assert refreshed == [0]  # the account being checked
    may[0] = True
    keeper.keep()
    keeper.keep()
    assert refreshed == [1] and str(events[-1]) == "prices: refreshing the tab, so the chart loads the candles it missed while disconnected"


def test_a_tab_in_use_is_never_refreshed_and_its_held_candles_dont_wait_for_a_refresh() -> None:
    events: list[Event] = []
    now, may, refreshed = [1000.0], [False], [0]

    def refresh() -> None:
        refreshed[0] += 1

    feed = reconnected(events, refreshes=True, now=now)
    stream = feed.prices
    assert stream is not None
    keeper = ChartRefresh(stream, refresh, events.append, may_refresh=lambda: may[0], in_use=lambda: True)
    now[0] += REFRESH_AFTER_S
    keeper.keep()
    wait(feed, now, 0)
    assert not any(isinstance(e, Missing) for e in events)  # the account being checked: still waiting
    may[0] = True
    keeper.keep()
    wait(feed, now, 0)
    assert kinds(events)[-2:] == [("Missing", 120_000), ("Bar", 240_000)]
    keeper.keep()
    assert refreshed == [0] and not stream.wants_refresh()


def test_the_trader_keeps_its_tab_while_an_entry_works_a_position_is_open_or_it_has_halted() -> None:
    r = Rig()
    assert not _in_use(r.trader, r.feed)
    armed = arm_stop(r)
    assert _in_use(r.trader, r.feed)
    r.trader.drop(armed)
    assert not _in_use(r.trader, r.feed)
    r.form.on_submit = [PLACED, FILLED]
    r.buy()
    assert r.trader.working is None and _in_use(r.trader, r.feed)  # the position
    hear(r.feed, CLOSED)
    assert not _in_use(r.trader, r.feed)
    r.trader.halted = "something it can't explain"
    assert _in_use(r.trader, r.feed)


def test_a_refresh_that_fails_is_told_and_not_tried_again_for_that_hole() -> None:
    events: list[Event] = []
    now, tries = [1000.0], [0]

    def refresh() -> None:
        tries[0] += 1
        raise FormError("refreshing the tab: net::ERR_INTERNET_DISCONNECTED")

    keeper = keeper_for(events, now, refresh, [True])
    now[0] += REFRESH_AFTER_S
    keeper.keep()
    keeper.keep()
    assert tries == [1] and "couldn't refresh the tab (FormError: refreshing the tab: net::ERR_INTERNET_DISCONNECTED)" in str(events[-1])


def test_connects_refresh_returns_once_the_account_is_checked_on_the_new_socket() -> None:
    r = Rig()

    def page_reloads() -> None:  # the reloaded page's account socket, then its reloads
        socket(r, PRIVATE, opened=False)
        socket(r, "9.1", opened=True)
        reloads(r, FLAT)

    r.form.on_reload = lambda: threading.Timer(0.05, page_reloads).start()
    _refresh(r.form, r.feed)
    assert r.form.did == ["reload"] and r.feed.resyncs == 1 and not r.feed.reconnecting

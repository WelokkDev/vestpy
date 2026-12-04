"""A stop entry on the local replica of the order form, with Playwright started on the
page's own thread, as `connect` does it. Never Vest itself.

Slow, so it only runs when asked for: uv run pytest -m browser
"""

from __future__ import annotations

import json
import time
from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest

from vestpy.cdp import Target
from vestpy.markets import NQ
from vestpy.trade import Halted, Limits, Trader
from vestpy.trade.events import Event, Sent, Triggered
from vestpy.trade.feed import LiveFeed
from vestpy.trade.form import OrderForm
from vestpy.trade.page_thread import PageThread

if TYPE_CHECKING:
    from playwright.sync_api import Page

playwright = pytest.importorskip("playwright.sync_api")
pytestmark = pytest.mark.browser

D = Decimal
REPLICA = (Path(__file__).parent / "order_form.html").read_text()
TAB = Target("tab1", "https://next.vestmarkets.com/trade/NQ-PERP", "NQ", "ws://127.0.0.1:9222/x")
LIMITS = Limits(account="Account 02 Instant", max_size=D("0.001"), max_loss=D("1"), max_leverage=10)


class ReplicaForm(OrderForm):
    def path(self) -> str:  # the replica is a page with no address
        return "/trade/NQ-PERP"


def _hear(feed: LiveFeed, socket: str, payload: dict[str, Any]) -> None:
    feed.received({"method": "Network.webSocketFrameReceived",
                   "params": {"requestId": socket, "response": {"opcode": 1, "payloadData": json.dumps(payload)}}})


def _book(bid: str, ask: str) -> dict[str, Any]:
    return {"channel": "NDX-USD-PERP@depth_0.25", "data": {"bids": [[bid, "2"]], "asks": [[ask, "2"]]}, "tsMs": 1}


def test_a_stop_entry_is_clicked_once_on_the_page_when_its_trigger_is_reached() -> None:
    page_thread = PageThread()
    page_thread.start()
    cleanup = ExitStack()
    opened: list[Page] = []

    def open_replica() -> ReplicaForm:
        started = playwright.sync_playwright().start()
        cleanup.callback(started.stop)
        try:
            chrome = started.chromium.launch(channel="chrome", headless=True)
        except playwright.Error as e:
            pytest.skip(f"no Chrome to test with: {e}")
        cleanup.callback(chrome.close)
        page = chrome.new_page()
        page.set_content(REPLICA)
        page.evaluate("settings => boot(settings)", {})
        opened.append(page)
        return ReplicaForm(page, settle_ms=120)

    try:
        form = page_thread.run(open_replica)
        clicks = lambda: cast("list[str]", page_thread.run(lambda: opened[0].evaluate("log")))  # noqa: E731
        feed = LiveFeed(TAB, NQ, on_change=page_thread.wake)
        feed.received({"method": "Network.webSocketCreated",
                       "params": {"requestId": "p", "url": "wss://ws.hz.vestmarkets.com/ws/private"}})
        _hear(feed, "p", {"channel": "account_state", "data": {
            "account_id": "acct", "orders": [], "positions": [], "order_intents": []}})
        _hear(feed, "b", _book("27333.5", "27333.75"))  # the replica's mid
        events: list[Event] = []
        trader = Trader(form, feed, LIMITS, NQ, page_thread=page_thread, live=True, wait_s=0.5, emit=events.append)

        ticket = trader.stop("buy", D("0.0001"), D("27335"), sl=D("27300"), tp=D("27400"))
        assert page_thread.run(form.read).size == D("0.0001") and clicks() == []
        _hear(feed, "b", _book("27334.5", "27334.75"))
        time.sleep(0.3)
        assert clicks() == []
        _hear(feed, "b", _book("27334.75", "27335"))
        with pytest.raises(Halted, match="no such order appeared"):  # nothing answers for Vest here
            trader.wait_filled(ticket, 10)
        assert clicks() == ["submit-long"]
        fired = next(e for e in events if isinstance(e, Triggered))
        sent = next(e for e in events if isinstance(e, Sent))
        print(f"trigger to click: {sent.at_ms - fired.at_ms} ms")
    finally:
        try:
            page_thread.run(cleanup.close)
        finally:
            page_thread.stop()

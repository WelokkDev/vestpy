"""A trader on a fake form and a real LiveFeed, with Vest's messages shaped as captured 2026-12-01.

`Rig()` is a live trader on NQ with a fresh bid/ask and an open account socket (and, with
`prices=`, a price stream). Its clocks are moved by hand: `now` for the feed and the stream,
`page_now` for how long the page's thread has been on a step.
The tests that drive a trader share it; conftest.py stops each rig's page thread.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

from vestpy.cdp import Target
from vestpy.markets import Market, from_list
from vestpy.prices.stream import PriceStream, setting
from vestpy.trade import Entry, Limits, Trader
from vestpy.trade.events import Emitter, Event
from vestpy.trade.feed import LiveFeed
from vestpy.trade.form import Fields, FormError, OrderForm
from vestpy.trade.page_thread import PageThread

D = Decimal
# Vest's market list as the page downloads it, cut to NAS100-PERP and BTC-PERP.
MARKET_LIST = (Path(__file__).parent / "exchange_info.json").read_text()


def listed(name: str) -> Market:
    """A market as `connect()` looks it up."""
    market = from_list(MARKET_LIST, name)
    assert market is not None
    return market


NQ = listed("NAS100-PERP")
TAB = Target("tab1", "https://next.vestmarkets.com/trade/NAS100-PERP", "NQ", "ws://127.0.0.1:9222/x")
LIMITS = Limits(account="Account 02 Instant", max_size=D("0.001"), max_loss=D("1"), max_leverage=10)
PRIVATE = "3.1042"


def order_msg(status: str, event: str, **kw: Any) -> dict[str, Any]:
    return {
        "order_id": "o1", "user_id": "u", "account_id": "acct", "position_id": "p1", "asset_id": 103,
        "symbol": "NDX-USD-PERP", "order_type": "market", "side": "buy", "quantity": "0.0001",
        "executed_quantity": "0", "collateral": "0", "price": "0", "leverage": "10", "time_in_force": "FOK",
        "status": status, "created_at": 1, "updated_at": 1, "reduce_only": False, "fee": "0",
        "position_order_type": "POSITION_ORDER_TYPE_OPEN", "event_type": f"ORDER_EVENT_TYPE_{event}", **kw,
    }


def position_msg(status: str, **kw: Any) -> dict[str, Any]:
    return {
        "position_id": "p1", "user_id": "u", "account_id": "acct", "account_type": 3, "symbol": "NDX-USD-PERP",
        "side": "long", "event_type": "POSITION_EVENT_TYPE_OPENED", "quantity": "0.0001", "open_price": "27213.5",
        "close_price": "0", "pnl": "0", "fee": "0", "funding": "0", "collateral": "0", "leverage": "10",
        "status": status, "timestamp": 1, **kw,
    }


def exit_msg(event: str, kind: str = "stop_loss", trigger: str = "27100", **kw: Any) -> dict[str, Any]:
    return {
        "event": event, "id": f"x-{kind}", "account_id": "acct", "position_id": "p1", "symbol": "NDX-USD-PERP",
        "kind": kind, "state": "active", "close_side": "sell", "size_mode": "full_position", "execution": "market",
        "trigger_price": trigger, "revision": 1, **kw,
    }


def account_msg(seq: int, orders: Any = (), positions: Any = (), exits: Any = (), **kw: Any) -> dict[str, Any]:
    data = {
        "event_id": f"e{seq}", "account_id": "acct", "account_seq": str(seq), "occurred_at": seq,
        "orders": list(orders), "positions": list(positions), "balances": [], "order_intents": list(exits),
        "orders_collateral": "0", "positions_collateral": "0", **kw,
    }
    return {"channel": "account_state", "data": data, "tsMs": seq}


PLACED = account_msg(4, [order_msg("pending", "PLACED")], [position_msg("waiting", quantity="0")],
                  [exit_msg("CREATED"), exit_msg("CREATED", "take_profit", "27400")])
FILLED = account_msg(6, [order_msg("filled", "FILLED", executed_quantity="0.0001", execution_price="27213.5", fee="0.000069")],
                  [position_msg("opened")], [exit_msg("ACTIVATED"), exit_msg("ACTIVATED", "take_profit", "27400")],
                  final_balance={"amount": "499.73"})
CLOSED = account_msg(8, [order_msg("filled", "FILLED", order_id="o2", side="sell", executed_quantity="0.0001",
                             execution_price="27188", position_order_type="POSITION_ORDER_TYPE_CLOSE",
                             close_reason="user_requested")],
                  [position_msg("closed", close_price="27188", close_reason="user_requested")],
                  [exit_msg("CANCELED", reason="position_closed"), exit_msg("CANCELED", "take_profit", "27400")])
NOT_FILLED = account_msg(6, [order_msg("cancelled", "CANCELLED")], [position_msg("closed", quantity="0")],
                      [exit_msg("CANCELED"), exit_msg("CANCELED", "take_profit", "27400")])
LIMIT_PLACED = account_msg(4, [order_msg("pending", "PLACED", order_type="limit", price="27000")], [], [exit_msg("CREATED", trigger="26900")])
LIMIT_RESTS = account_msg(6, [order_msg("accepted", "UPDATED", order_type="limit", price="27000")])


class FakeForm(OrderForm):
    def __init__(self, feed: LiveFeed) -> None:
        self.feed = feed
        self.shown = "02 Account 02 Instant"
        self.at = "/trade/NAS100-PERP"
        self.counts = {"active-positions": 0, "open-orders": 0}
        self.money = (D("0"), D("0"))
        self.left = D("8.90")
        self.ids: list[str] = []
        self.notice_error = False
        self.lev = 10
        self.dialog = False
        self.enabled = True
        self.account_after_fill = ""
        self.tamper: Callable[[Fields], Fields] = lambda f: f
        self.fields: Fields | None = None
        self.did: list[str] = []
        self.on_submit: list[dict[str, Any]] = []
        self.on_close: list[dict[str, Any]] = []
        self.on_cancel: list[dict[str, Any]] = []
        self.submit_error: Exception | None = None
        self.close_error: Exception | None = None
        self.after_close: Callable[[], None] = lambda: None
        self.on_reload: Callable[[], None] = lambda: None
        self.loaded = True

    def use(self, page: object) -> None:
        self.did.append(f"use {page}")

    def wait_loaded(self, timeout_ms: int = 20_000) -> None:
        if not self.loaded:
            raise FormError("the page never showed the account's trading power")

    def say(self, messages: list[dict[str, Any]]) -> None:
        for i, m in enumerate(messages):  # arrives on the feed's thread, shortly after the click
            threading.Timer(0.02 * (i + 1), hear, (self.feed, m)).start()

    def path(self) -> str:
        return self.at

    def account(self) -> str:
        return self.shown

    def count(self, tab: str) -> int:
        return self.counts[tab]

    def until(self, check: Callable[[], bool]) -> bool:
        for _ in range(50):
            if check():
                return True
            time.sleep(0.01)
        return check()

    def committed(self) -> tuple[D, D]:
        return self.money

    def drawdown_left(self) -> D:
        return self.left

    def position_ids(self) -> list[str]:
        return self.ids

    def notices(self) -> str:
        if self.notice_error:
            raise TimeoutError("page is busy")
        return "page notice"

    def dialog_open(self) -> bool:
        return self.dialog

    def fill(self, entry: Entry, unit: str) -> None:
        self.did.append("fill")
        value = entry.size * (entry.price or D("27213"))
        blank = Fields("", None, "", None, "", False, self.lev, False, None, None, None, None, value)
        self.fields = blank.expected(entry, unit)
        self.shown = self.account_after_fill or self.shown

    def fill_exit(self, size: D, price: D, unit: str) -> None:
        self.did.append(f"fill_exit {size} at {price}")
        self.fields = Fields("limit", size, unit, price, "GTC", True, self.lev, False, None, None, None, None, size * price)

    def read(self) -> Fields:
        assert self.fields is not None
        return self.tamper(self.fields)

    def clear(self) -> None:
        self.did.append("clear")

    def can_submit(self, side: str) -> bool:
        return self.enabled

    def submit(self, side: str) -> None:
        self.did.append(f"submit {side}")
        if self.submit_error is not None:
            raise self.submit_error
        self.say(self.on_submit)

    def leverage(self) -> int:
        return self.lev

    def set_leverage(self, value: int) -> None:
        self.did.append(f"leverage {value}")
        self.lev = value

    def press_close(self, position_id: str, size: D | None = None) -> None:
        self.did.append(f"close {position_id}")
        if self.close_error is not None:
            raise self.close_error
        self.say(self.on_close)
        self.after_close()

    def press_cancel(self, order_id: str) -> None:
        self.did.append(f"cancel {order_id}")
        self.say(self.on_cancel)

    def reload(self) -> None:
        self.did.append("reload")
        self.on_reload()


def hear(feed: LiveFeed, payload: dict[str, Any], socket: str = PRIVATE) -> None:
    feed.received({"method": "Network.webSocketFrameReceived",
                 "params": {"requestId": socket, "response": {"opcode": 1, "payloadData": json.dumps(payload)}}})


def book_msg(bid: str = "27212.5", ask: str = "27213.5") -> dict[str, Any]:
    return {"channel": "NDX-USD-PERP@depth_0.25", "data": {"bids": [[bid, "2"]], "asks": [[ask, "2"]]}, "tsMs": 1}


RIGS: list[Rig] = []


class Rig:
    def __init__(
        self,
        *,
        live: bool = True,
        limits: Limits = LIMITS,
        listener: Callable[[Event], None] | None = None,
        prices: str | None = None,
        timing: bool = False,
        reattach: bool = False,
    ) -> None:
        RIGS.append(self)
        self.now = 1000.0
        self.page_now = 1000.0  # its own clock, so moving `now` never makes a page call look stuck
        self.page = PageThread(clock=lambda: self.page_now)
        self.page.start()
        self.events: list[Event] = []
        self.emit = emit = Emitter(listener or self.events.append)
        self.stream = None if prices is None else PriceStream(setting(prices), NQ, emit, clock=lambda: self.now)
        self.feed = LiveFeed(TAB, NQ, clock=lambda: self.now, emit=emit, on_change=self.page.wake, prices=self.stream,
                             reattach=reattach)
        self.feed.received({"method": "Network.webSocketCreated",
                          "params": {"requestId": PRIVATE, "url": "wss://ws.hz.vestmarkets.com/ws/private"}})
        hear(self.feed, book_msg(), "53.1")
        self.form = FakeForm(self.feed)
        self.trader = Trader(
            self.form, self.feed, limits, NQ, page_thread=self.page, live=live, wait_s=0.3, emit=emit, clock=lambda: self.now,
            timing=timing,
        )

    @property
    def logs(self) -> list[str]:
        return [str(e) for e in self.events]

    def buy(self, size: str = "0.0001", sl: str = "27100", tp: str | None = "27400") -> Any:
        return self.trader.market("buy", D(size), sl=D(sl), tp=None if tp is None else D(tp))

    def submitted(self) -> int:
        return sum(d.startswith("submit") for d in self.form.did)


def resting_rig() -> Rig:
    r = Rig()
    r.form.on_submit = [LIMIT_PLACED, LIMIT_RESTS]
    return r


def arm_stop(r: Rig, trigger: str = "27220", sl: str = "27100", tp: str | None = "27400") -> Any:
    return r.trader.stop("buy", D("0.0001"), D(trigger), sl=D(sl), tp=None if tp is None else D(tp))

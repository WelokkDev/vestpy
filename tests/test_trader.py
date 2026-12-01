"""The trader against a fake form and a real LiveFeed, with messages shaped as captured 2026-12-01."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from typing import Any, cast

import pytest

from vestpy.cdp import Target
from vestpy.fields import UnexpectedShape
from vestpy.markets import GOLD, NQ
from vestpy.trade import Entry, Halted, Limits, Refused, Rejected, Trader
from vestpy.trade.account import parse_account
from vestpy.trade.feed import LiveFeed
from vestpy.trade.form import Fields, FormError, OrderForm

D = Decimal
TAB = Target("tab1", "https://next.vestmarkets.com/trade/NQ-PERP", "NQ", "ws://127.0.0.1:9222/x")
LIMITS = Limits(account="Account 02 Instant", max_size=D("0.001"), max_loss=D("1"), max_leverage=10)
PRIVATE = "3.1042"


def _order(status: str, event: str, **kw: Any) -> dict[str, Any]:
    return {
        "order_id": "o1", "user_id": "u", "account_id": "acct", "position_id": "p1", "asset_id": 103,
        "symbol": "NDX-USD-PERP", "order_type": "market", "side": "buy", "quantity": "0.0001",
        "executed_quantity": "0", "collateral": "0", "price": "0", "leverage": "10", "time_in_force": "FOK",
        "status": status, "created_at": 1, "updated_at": 1, "reduce_only": False, "fee": "0",
        "position_order_type": "POSITION_ORDER_TYPE_OPEN", "event_type": f"ORDER_EVENT_TYPE_{event}", **kw,
    }


def _position(status: str, **kw: Any) -> dict[str, Any]:
    return {
        "position_id": "p1", "user_id": "u", "account_id": "acct", "account_type": 3, "symbol": "NDX-USD-PERP",
        "side": "long", "event_type": "POSITION_EVENT_TYPE_OPENED", "quantity": "0.0001", "open_price": "27213.5",
        "close_price": "0", "pnl": "0", "fee": "0", "funding": "0", "collateral": "0", "leverage": "10",
        "status": status, "timestamp": 1, **kw,
    }


def _exit(event: str, kind: str = "stop_loss", trigger: str = "27100", **kw: Any) -> dict[str, Any]:
    return {
        "event": event, "id": f"x-{kind}", "account_id": "acct", "position_id": "p1", "symbol": "NDX-USD-PERP",
        "kind": kind, "state": "active", "close_side": "sell", "size_mode": "full_position", "execution": "market",
        "trigger_price": trigger, "revision": 1, **kw,
    }


def _account(seq: int, orders: Any = (), positions: Any = (), exits: Any = (), **kw: Any) -> dict[str, Any]:
    data = {
        "event_id": f"e{seq}", "account_id": "acct", "account_seq": str(seq), "occurred_at": seq,
        "orders": list(orders), "positions": list(positions), "balances": [], "order_intents": list(exits),
        "orders_collateral": "0", "positions_collateral": "0", **kw,
    }
    return {"channel": "account_state", "data": data, "tsMs": seq}


PLACED = _account(4, [_order("pending", "PLACED")], [_position("waiting", quantity="0")],
                  [_exit("CREATED"), _exit("CREATED", "take_profit", "27400")])
FILLED = _account(6, [_order("filled", "FILLED", executed_quantity="0.0001", execution_price="27213.5", fee="0.000069")],
                  [_position("opened")], [_exit("ACTIVATED"), _exit("ACTIVATED", "take_profit", "27400")],
                  final_balance={"amount": "499.73"})
CLOSED = _account(8, [_order("filled", "FILLED", order_id="o2", side="sell", executed_quantity="0.0001",
                             execution_price="27188", position_order_type="POSITION_ORDER_TYPE_CLOSE",
                             close_reason="user_requested")],
                  [_position("closed", close_price="27188", close_reason="user_requested")],
                  [_exit("CANCELED", reason="position_closed"), _exit("CANCELED", "take_profit", "27400")])
NOT_FILLED = _account(6, [_order("cancelled", "CANCELLED")], [_position("closed", quantity="0")],
                      [_exit("CANCELED"), _exit("CANCELED", "take_profit", "27400")])
LIMIT_PLACED = _account(4, [_order("pending", "PLACED", order_type="limit", price="27000")], [], [_exit("CREATED", trigger="26900")])
LIMIT_RESTS = _account(6, [_order("accepted", "UPDATED", order_type="limit", price="27000")])


class FakeForm(OrderForm):
    def __init__(self, feed: LiveFeed) -> None:
        self.feed = feed
        self.shown = "02 Account 02 Instant"
        self.at = "/trade/NQ-PERP"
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

    def say(self, messages: list[dict[str, Any]]) -> None:
        for i, m in enumerate(messages):  # arrives on the feed's thread, shortly after the click
            threading.Timer(0.02 * (i + 1), _hear, (self.feed, m)).start()

    def path(self) -> str:
        return self.at

    def account(self) -> str:
        return self.shown

    def count(self, tab: str) -> int:
        return self.counts[tab]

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

    def press_close(self, position_id: str) -> None:
        self.did.append(f"close {position_id}")
        if self.close_error is not None:
            raise self.close_error
        self.say(self.on_close)

    def press_cancel(self, order_id: str) -> None:
        self.did.append(f"cancel {order_id}")
        self.say(self.on_cancel)


def _hear(feed: LiveFeed, payload: dict[str, Any], socket: str = PRIVATE) -> None:
    feed.received({"method": "Network.webSocketFrameReceived",
                 "params": {"requestId": socket, "response": {"opcode": 1, "payloadData": json.dumps(payload)}}})


def _book(bid: str = "27212.5", ask: str = "27213.5") -> dict[str, Any]:
    return {"channel": "NDX-USD-PERP@depth_0.25", "data": {"bids": [[bid, "2"]], "asks": [[ask, "2"]]}, "tsMs": 1}


class Rig:
    def __init__(self, *, live: bool = True, limits: Limits = LIMITS) -> None:
        self.now = 1000.0
        self.feed = LiveFeed(TAB, NQ, clock=lambda: self.now)
        self.feed.received({"method": "Network.webSocketCreated",
                          "params": {"requestId": PRIVATE, "url": "wss://ws.hz.vestmarkets.com/ws/private"}})
        _hear(self.feed, _book(), "53.1")
        self.form = FakeForm(self.feed)
        self.logs: list[str] = []
        self.trader = Trader(self.form, self.feed, limits, NQ, live=live, wait_s=0.3, log=self.logs.append)

    def buy(self, size: str = "0.0001", sl: str = "27100", tp: str | None = "27400") -> Any:
        return self.trader.market("buy", D(size), sl=D(sl), tp=None if tp is None else D(tp))

    def submitted(self) -> int:
        return sum(d.startswith("submit") for d in self.form.did)


def test_a_market_entry_is_sent_once_and_confirmed_with_its_stop() -> None:
    r = Rig()
    r.form.on_submit = [PLACED, FILLED]
    t = r.buy()
    assert r.form.did == ["fill", "submit buy"]
    assert t.order.status == "filled" and t.order.fill_price == D("27213.5") and t.position.status == "opened"
    assert r.trader.halted is None and r.feed.state.balance == D("499.73")


def test_closing_is_confirmed_and_leaves_no_stop_behind() -> None:
    r = Rig()
    r.form.on_submit, r.form.on_close = [PLACED, FILLED], [CLOSED]
    r.buy()
    p = r.trader.close("p1")
    assert p is not None and p.close_price == D("27188") and r.feed.state.open_positions() == []


def test_nothing_is_sent_unless_live() -> None:
    r = Rig(live=False)
    assert r.buy().order is None
    assert r.trader.close("p1") is None and r.trader.cancel("o1") is None
    r.trader.set_leverage(10)
    assert r.form.did == ["fill", "clear"]


WRONG: list[tuple[Callable[[Rig], object], str]] = [
    (lambda r: setattr(r.form, "shown", "01 Account 01 Primary"), "Account 01"),
    (lambda r: setattr(r.form, "at", "/trade/GC-PERP"), "GC-PERP"),
    (lambda r: setattr(r.form, "dialog", True), "pop-up"),
    (lambda r: r.form.counts.update({"active-positions": 1}), "1 positions"),
    (lambda r: r.form.counts.update({"open-orders": 2}), "2 orders"),
    (lambda r: setattr(r.form, "money", (D("0.27"), D("0"))), "must show none"),
    (lambda r: setattr(r.form, "money", (D("0"), D("0.27"))), "must show none"),
    (lambda r: setattr(r.form, "left", D("0.01")), "account closes"),
    (lambda r: setattr(r.form, "shown", "02 Account 02 Primary"), "Account 02 Primary"),
    (lambda r: r.feed.received({"method": "Network.webSocketCreated", "params": {
        "requestId": "9.9", "url": "wss://ws.hz.vestmarkets.com/ws/private"}}), "reconnected"),
    (lambda r: setattr(r.form, "lev", 50), "leverage"),
    (lambda r: setattr(r.form, "enabled", False), "won't accept"),
    (lambda r: setattr(r, "now", r.now + 3), "old"),
    (lambda r: setattr(r, "now", r.now + 60), "silent"),
    (lambda r: r.feed.received({"method": "Network.webSocketClosed", "params": {"requestId": PRIVATE}}), "closed"),
    (lambda r: r.feed.ended("gone"), "lost the tab"),
    (lambda r: _hear(r.feed, {"channel": "account_state", "data": {}}), "can't read"),
    (lambda r: _hear(r.feed, FILLED), "feed shows an open"),
]


@pytest.mark.parametrize(("change", "why"), WRONG)
def test_an_entry_is_refused_when_anything_is_off(change: Callable[[Rig], object], why: str) -> None:
    r = Rig()
    change(r)
    with pytest.raises(Refused, match=why):
        r.buy()
    assert r.submitted() == 0


@pytest.mark.parametrize(
    ("kw", "why"),
    [
        ({"size": "0.0011"}, "over the limit"),
        ({"size": "0"}, "positive multiple"),
        ({"size": "-0.0001"}, "positive multiple"),
        ({"size": "0.00015"}, "positive multiple"),
        ({"sl": "27100.1"}, "positive multiple"),
        ({"sl": "27300"}, "wrong side"),
        ({"sl": "27213"}, "wrong side"),
        ({"tp": "27000"}, "wrong side"),
        ({"size": "0.001", "sl": "26000"}, "over the limit of"),
    ],
)
def test_an_order_outside_the_limits_is_refused_before_the_form_is_touched(kw: dict[str, Any], why: str) -> None:
    r = Rig()
    with pytest.raises(Refused, match=why):
        r.buy(**kw)
    assert r.form.did == []


@pytest.mark.parametrize("side,price,sl", [("buy", "27213.5", "27100"), ("buy", "27300", "27100"), ("sell", "27212.5", "27400"), ("sell", "27120", "27400")])
def test_a_limit_that_would_fill_immediately_is_refused(side: Any, price: str, sl: str) -> None:
    r = Rig()
    with pytest.raises(Refused, match="fill immediately"):
        r.trader.limit(side, D("0.0001"), D(price), sl=D(sl))
    assert r.form.did == []


@pytest.mark.parametrize(
    "tamper",
    [
        {"size": D("0.0037")}, {"unit": "USD"}, {"order_type": "limit"}, {"tif": "IOC"}, {"reduce_only": True},
        {"exits_on": False}, {"exits_unit": "usd"}, {"exits_as_limit": True}, {"sl": None}, {"sl": D("2710")},
        {"tp": None}, {"order_value": None}, {"order_value": D("100.92")}, {"leverage": 50},
    ],
)
def test_the_form_must_read_back_exactly_as_asked(tamper: dict[str, Any]) -> None:
    r = Rig()
    r.form.tamper = lambda f: replace(f, **tamper)
    with pytest.raises(Refused):
        r.buy()
    assert r.submitted() == 0 and r.form.did[-1] == "clear"


def test_the_account_is_checked_again_just_before_the_click() -> None:
    r = Rig()
    r.form.account_after_fill = "01 Account 01 Primary"
    with pytest.raises(Refused, match="Account 01"):
        r.buy()
    assert r.submitted() == 0


def test_no_answer_after_the_click_halts_and_is_never_retried() -> None:
    r = Rig()
    with pytest.raises(Halted, match="no such order appeared"):
        r.buy()
    with pytest.raises(Halted):
        r.buy()
    assert r.submitted() == 1


def test_a_click_that_errors_halts_because_it_may_have_gone_through() -> None:
    r = Rig()
    r.form.submit_error = TimeoutError("boom")
    with pytest.raises(Halted, match="may have gone through"):
        r.buy()
    assert r.submitted() == 1 and r.trader.halted is not None


def test_an_entry_vest_does_not_fill_is_reported_and_does_not_halt() -> None:
    r = Rig()
    r.form.on_submit = [PLACED, NOT_FILLED]
    with pytest.raises(Rejected, match="cancelled"):
        r.buy()
    assert r.trader.halted is None


def _with(message: dict[str, Any], **data: Any) -> dict[str, Any]:
    return {**message, "data": {**message["data"], **data}}


@pytest.mark.parametrize(
    "filled",
    [
        _with(FILLED, order_intents=[]),
        _with(FILLED, order_intents=[_exit("ACTIVATED", trigger="27000"), _exit("ACTIVATED", "take_profit", "27400")]),
        _with(FILLED, order_intents=[_exit("ACTIVATED")]),
        _with(FILLED, order_intents=[_exit("ACTIVATED", execution="limit"), _exit("ACTIVATED", "take_profit", "27400")]),
        _with(FILLED, orders=[_order("filled", "FILLED", executed_quantity="0.00005", execution_price="27213.5")]),
    ],
    ids=["no exits", "wrong stop", "no target", "stop is a limit", "part filled"],
)
def test_a_fill_without_its_confirmed_stop_is_closed_at_once(filled: dict[str, Any]) -> None:
    r = Rig()
    placed = _with(PLACED, order_intents=[])
    r.form.on_submit, r.form.on_close = [placed, filled], [CLOSED]
    with pytest.raises(Halted):
        r.buy()
    assert r.form.did.count("close p1") == 1 and r.feed.state.open_positions() == []
    with pytest.raises(Halted):
        r.buy()
    assert r.submitted() == 1


def test_someone_elses_order_is_left_alone_and_halts() -> None:
    r = Rig()
    r.form.on_submit = [_with(FILLED, orders=[_order("filled", "FILLED", quantity="0.0037", executed_quantity="0.0037")])]
    with pytest.raises(Halted, match="no such order"):
        r.buy()
    assert not any(d.startswith("close") for d in r.form.did)


@pytest.mark.parametrize("status", ["accepted", "working", "partially_filled", "pending"])
def test_an_order_in_a_state_we_do_not_know_is_cancelled_and_never_called_rejected(status: str) -> None:
    r = Rig()
    r.form.on_submit = [PLACED, _account(6, [_order(status, "UPDATED")])]
    r.form.on_cancel = [NOT_FILLED]
    with pytest.raises(Halted):
        r.buy()
    assert "cancel o1" in r.form.did and r.submitted() == 1


def test_a_part_filled_then_cancelled_entry_is_closed() -> None:
    r = Rig()
    part = _account(6, [_order("cancelled", "CANCELLED", executed_quantity="0.00005")], [_position("opened")], [_exit("ACTIVATED")])
    r.form.on_submit, r.form.on_close = [PLACED, part], [CLOSED]
    with pytest.raises(Halted):
        r.buy()
    assert "close p1" in r.form.did and r.feed.state.open_positions() == []


def test_a_fill_with_no_position_message_is_still_closed() -> None:
    r = Rig()
    r.form.on_submit = [_account(6, [_order("filled", "FILLED", executed_quantity="0.0001")])]
    r.form.on_close = [CLOSED]
    with pytest.raises(Halted):
        r.buy()
    assert "close p1" in r.form.did


def test_a_page_error_while_reporting_still_halts() -> None:
    r = Rig()
    r.form.notice_error = True
    with pytest.raises(Halted, match="unreadable"):
        r.buy()
    with pytest.raises(Halted):
        r.buy()
    assert r.submitted() == 1


def test_an_emergency_close_that_fails_still_halts() -> None:
    r = Rig()
    r.form.on_submit = [_with(PLACED, order_intents=[]), _with(FILLED, order_intents=[])]
    r.form.close_error = TimeoutError("covered")
    with pytest.raises(Halted, match="stop isn't confirmed"):
        r.buy()
    assert r.trader.halted is not None and any("TimeoutError" in line for line in r.logs)


def test_a_stop_that_fires_at_once_is_not_a_fault() -> None:
    r = Rig()
    stopped = _account(8, [_order("filled", "FILLED", executed_quantity="0.0001")],
                       [_position("closed", close_reason="stop_loss")],
                       [_exit("COMPLETED"), _exit("CANCELED", "take_profit", "27400")])
    r.form.on_submit = [PLACED, stopped]
    assert r.buy().position.status == "closed" and r.trader.halted is None


def test_a_feed_that_dies_after_the_click_halts() -> None:
    r = Rig()
    r.form.on_submit = [PLACED]
    threading.Timer(0.1, r.feed.ended, ("gone",)).start()
    with pytest.raises(Halted):
        r.buy()
    assert r.trader.halted is not None


def test_flatten_closes_what_the_page_shows_even_when_halted_and_opened_earlier() -> None:
    r = Rig()
    r.trader.halted = "something"
    r.form.ids, r.form.on_close = ["p1"], [CLOSED]
    r.trader.flatten()
    assert r.form.did == ["close p1"]


def test_flatten_halts_if_the_page_still_shows_something() -> None:
    r = Rig()
    r.form.ids, r.form.on_close = ["p0", "p1"], [CLOSED]
    r.form.counts["active-positions"] = 1
    with pytest.raises(Halted, match="not flat"):
        r.trader.flatten()
    assert r.form.did == ["close p0", "close p1"]


def test_a_resting_limit_is_confirmed_and_cancelled() -> None:
    r = Rig()
    r.form.on_submit = [LIMIT_PLACED, LIMIT_RESTS]
    r.form.on_cancel = [_account(8, [_order("cancelled", "CANCELLED", order_type="limit", price="27000")])]
    t = r.trader.limit("buy", D("0.0001"), D("27000"), sl=D("26900"))
    assert t.order is not None and t.order.status == "accepted"
    o = r.trader.cancel("o1")
    assert o is not None and o.status == "cancelled" and r.feed.state.resting_orders() == []


def _resting() -> Rig:
    r = Rig()
    r.form.on_submit = [LIMIT_PLACED, LIMIT_RESTS]
    return r


LIMIT_FILLED = _account(8, [_order("filled", "FILLED", order_type="limit", price="27000", executed_quantity="0.0001")],
                        [_position("opened")], [_exit("ACTIVATED", trigger="26900")])


def test_a_limit_fill_is_confirmed_with_its_stop() -> None:
    r = _resting()
    t = r.trader.limit("buy", D("0.0001"), D("27000"), sl=D("26900"))
    assert r.trader.wait_filled(t, 0.05) is None
    r.form.say([LIMIT_FILLED])
    got = r.trader.wait_filled(t, 1)
    assert got is not None and got.position is not None and got.position.status == "opened"


def test_a_limit_that_fills_without_its_stop_is_closed() -> None:
    r = _resting()
    t = r.trader.limit("buy", D("0.0001"), D("27000"), sl=D("26900"))
    r.form.on_close = [CLOSED]
    r.form.say([_with(LIMIT_FILLED, order_intents=[_exit("CANCELED", trigger="26900")])])
    with pytest.raises(Halted):
        r.trader.wait_filled(t, 1)
    assert "close p1" in r.form.did


def test_a_cancel_works_with_a_stale_book_and_closes_what_filled_first() -> None:
    r = _resting()
    t = r.trader.limit("buy", D("0.0001"), D("27000"), sl=D("26900"))
    r.now += 10
    r.form.on_cancel, r.form.on_close = [LIMIT_FILLED], [CLOSED]
    with pytest.raises(Halted, match="filled before the cancel"):
        r.trader.cancel(t.order.order_id if t.order else "")
    assert r.form.did[-2:] == ["cancel o1", "close p1"]


def test_cancelling_an_order_from_before_we_attached_halts_if_unconfirmed() -> None:
    r = Rig()
    with pytest.raises(Halted, match="wasn't confirmed"):
        r.trader.cancel("older")


@pytest.mark.parametrize("name", ["", "02", "Instant", "Account 0", "Account 02"])
def test_the_account_must_be_named_in_full(name: str) -> None:
    with pytest.raises(ValueError, match="full name"):
        Limits(account=name, max_size=D("1"), max_loss=D("1"), max_leverage=10)


def test_a_resting_limit_without_a_stop_is_cancelled() -> None:
    r = Rig()
    r.form.on_submit = [_with(LIMIT_PLACED, order_intents=[]), LIMIT_RESTS]
    r.form.on_cancel = [_account(8, [_order("cancelled", "CANCELLED", order_type="limit", price="27000")])]
    with pytest.raises(Halted, match="stop isn't confirmed"):
        r.trader.limit("buy", D("0.0001"), D("27000"), sl=D("26900"))
    assert "cancel o1" in r.form.did


def test_a_stop_left_behind_after_a_close_halts() -> None:
    r = Rig()
    r.form.on_submit, r.form.on_close = [PLACED, FILLED], [_with(CLOSED, order_intents=[_exit("CANCELED")])]
    r.buy()
    with pytest.raises(Halted, match="still there"):
        r.trader.close("p1")


def test_a_message_for_another_account_breaks_the_feed() -> None:
    r = Rig()
    _hear(r.feed, _account(2))
    _hear(r.feed, _with(_account(4), account_id="other"))
    assert r.feed.problem() is not None and "different account" in (r.feed.problem() or "")


@pytest.mark.parametrize("change", [{"quantity": "x"}, {"quantity": "NaN"}, {"quantity": 1}, {"side": None}])
def test_an_account_message_that_does_not_fit_is_refused(change: dict[str, Any]) -> None:
    with pytest.raises(UnexpectedShape):
        parse_account(_account(4, [{**_order("pending", "PLACED"), **change}]))


def test_a_second_entry_waits_for_its_own_order_not_the_first_one() -> None:
    r = Rig()
    r.form.on_submit, r.form.on_close = [PLACED, FILLED], [CLOSED]
    r.buy()
    r.trader.close("p1")
    r.form.on_submit = [
        _account(10, [_order("filled", "FILLED", order_id="o3", position_id="p2", executed_quantity="0.0001")],
                 [_position("opened", position_id="p2")],
                 [_exit("ACTIVATED", position_id="p2", id="y1"),
                  _exit("ACTIVATED", "take_profit", "27400", position_id="p2", id="y2")])
    ]
    assert r.buy().order.order_id == "o3"


def test_someone_elses_close_order_is_not_mistaken_for_the_entry() -> None:
    r = Rig()
    r.form.on_submit = [_account(3, [_order("filled", "FILLED", order_id="o9", side="sell",
                                            position_order_type="POSITION_ORDER_TYPE_CLOSE")]), PLACED, FILLED]
    assert r.buy().order.order_id == "o1"


def test_leverage_over_the_limit_is_never_set() -> None:
    r = Rig()
    with pytest.raises(Refused, match="over the limit"):
        r.trader.set_leverage(20)
    r.trader.set_leverage(10)
    assert r.form.did == ["leverage 10"]


def test_it_never_closes_on_another_account() -> None:
    r = Rig()
    r.form.on_submit, r.form.on_close = [PLACED, FILLED], [CLOSED]
    r.buy()
    r.form.shown = "01 Account 01 Primary"
    with pytest.raises(Halted, match="Account 01"):
        r.trader.close("p1")
    assert not any(d.startswith("close") for d in r.form.did)


def test_a_filled_entry_whose_stop_was_created_but_never_went_active_is_closed() -> None:
    r = Rig()
    r.form.on_submit, r.form.on_close = [PLACED, _with(FILLED, order_intents=[])], [CLOSED]
    with pytest.raises(Halted, match="stop isn't confirmed"):
        r.buy()
    assert "close p1" in r.form.did


def test_losing_the_feed_while_a_limit_rests_halts() -> None:
    r = _resting()
    t = r.trader.limit("buy", D("0.0001"), D("27000"), sl=D("26900"))
    r.feed.ended("gone")
    with pytest.raises(Halted, match="limit order is out there"):
        r.trader.wait_filled(t, 0.05)


def test_an_error_after_a_limit_fills_halts(monkeypatch: pytest.MonkeyPatch) -> None:
    r = _resting()
    t = r.trader.limit("buy", D("0.0001"), D("27000"), sl=D("26900"))
    r.form.on_close = [CLOSED]
    r.form.say([LIMIT_FILLED])

    def boom(*_a: object, **_k: object) -> bool:
        raise RuntimeError("boom")

    monkeypatch.setattr(r.trader, "_protected", boom)
    with pytest.raises(Halted, match="boom"):
        r.trader.wait_filled(t, 1)
    assert "close p1" in r.form.did


def test_nothing_is_cancelled_on_another_account() -> None:
    r = _resting()
    r.trader.limit("buy", D("0.0001"), D("27000"), sl=D("26900"))
    r.form.shown = "01 Account 01 Primary"
    with pytest.raises(Halted, match="Account 01"):
        r.trader.cancel("o1")
    assert not any(d.startswith("cancel") for d in r.form.did)


def test_a_halted_trader_does_not_change_leverage() -> None:
    r = Rig()
    r.trader.halted = "something"
    with pytest.raises(Halted):
        r.trader.set_leverage(10)
    assert r.form.did == []


def test_a_submit_the_page_refuses_sends_nothing_and_does_not_halt() -> None:
    r = Rig()
    r.form.submit_error = FormError("the page won't accept the order")
    with pytest.raises(Refused, match="won't accept"):
        r.buy()
    assert r.trader.halted is None and r.form.did[-1] == "clear"


def test_a_market_that_can_only_be_recorded_is_refused() -> None:
    r = Rig()
    with pytest.raises(Refused, match="only be recorded"):
        Trader(r.form, r.feed, LIMITS, GOLD)


def test_the_feed_breaks_when_its_tab_leaves_vest() -> None:
    class Leaves:
        def __init__(self) -> None:
            self.sent: list[str] = []
            self.left = [{"method": "Page.frameNavigated", "params": {"frame": {"url": "https://search.example/?q=words"}}}]

        def send(self, method: str, params: dict[str, object] | None = None) -> int:
            self.sent.append(method)
            return 1

        def recv(self) -> dict[str, object] | None:
            return cast(dict[str, object], self.left.pop())

        def close(self) -> None:
            pass

    session = Leaves()
    feed = LiveFeed(TAB, NQ, connect=lambda _u: session)
    feed.run()
    assert session.sent == ["Page.enable", "Network.enable", "Page.reload"]
    assert feed.problem() == "lost the tab (the tab left Vest)"

"""The trader against a fake form and a real LiveFeed, with messages shaped as captured 2026-12-01."""

from __future__ import annotations

import os
import signal
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from typing import Any, cast

import pytest
from rig import (
    CLOSED,
    FILLED,
    LIMIT_PLACED,
    LIMIT_RESTS,
    LIMITS,
    NOT_FILLED,
    NQ,
    PLACED,
    PRIVATE,
    TAB,
    Rig,
    account_msg,
    arm_stop,
    book_msg,
    exit_msg,
    hear,
    order_msg,
    position_msg,
    resting_rig,
)

from vestpy.fields import UnexpectedShape
from vestpy.markets import GOLD
from vestpy.messages import TopOfBook
from vestpy.trade import Entry, Halted, Limits, Refused, Rejected, Trader
from vestpy.trade.account import AccountState, parse_account
from vestpy.trade.events import Disarmed, Emitter, Event, OrderFilled, PositionClosed, reported
from vestpy.trade.feed import LiveFeed
from vestpy.trade.form import Fields, FormError
from vestpy.trade.rules import reached

D = Decimal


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
        "requestId": "9.9", "url": "wss://ws.hz.vestmarkets.com/ws/private"}}), "checking the account"),
    (lambda r: setattr(r.form, "lev", 50), "leverage"),
    (lambda r: setattr(r.form, "enabled", False), "won't accept"),
    (lambda r: setattr(r, "now", r.now + 3), "old"),
    (lambda r: setattr(r, "now", r.now + 60), "silent"),
    (lambda r: r.feed.received({"method": "Network.webSocketClosed", "params": {"requestId": PRIVATE}}), "lost its account socket"),
    (lambda r: r.feed.ended("gone"), "lost the tab"),
    (lambda r: hear(r.feed, {"channel": "account_state", "data": {}}), "can't read"),
    (lambda r: hear(r.feed, FILLED), "feed shows an open"),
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
        _with(FILLED, order_intents=[exit_msg("ACTIVATED", trigger="27000"), exit_msg("ACTIVATED", "take_profit", "27400")]),
        _with(FILLED, order_intents=[exit_msg("ACTIVATED")]),
        _with(FILLED, order_intents=[exit_msg("ACTIVATED", execution="limit"), exit_msg("ACTIVATED", "take_profit", "27400")]),
        _with(FILLED, orders=[order_msg("filled", "FILLED", executed_quantity="0.00005", execution_price="27213.5")]),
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
    r.form.on_submit = [_with(FILLED, orders=[order_msg("filled", "FILLED", quantity="0.0037", executed_quantity="0.0037")])]
    with pytest.raises(Halted, match="no such order"):
        r.buy()
    assert not any(d.startswith("close") for d in r.form.did)


@pytest.mark.parametrize("status", ["accepted", "working", "partially_filled", "pending"])
def test_an_order_in_a_state_we_do_not_know_is_cancelled_and_never_called_rejected(status: str) -> None:
    r = Rig()
    r.form.on_submit = [PLACED, account_msg(6, [order_msg(status, "UPDATED")])]
    r.form.on_cancel = [NOT_FILLED]
    with pytest.raises(Halted):
        r.buy()
    assert "cancel o1" in r.form.did and r.submitted() == 1


def test_a_part_filled_then_cancelled_entry_is_closed() -> None:
    r = Rig()
    part = account_msg(6, [order_msg("cancelled", "CANCELLED", executed_quantity="0.00005")], [position_msg("opened")], [exit_msg("ACTIVATED")])
    r.form.on_submit, r.form.on_close = [PLACED, part], [CLOSED]
    with pytest.raises(Halted):
        r.buy()
    assert "close p1" in r.form.did and r.feed.state.open_positions() == []


def test_a_fill_with_no_position_message_is_still_closed() -> None:
    r = Rig()
    r.form.on_submit = [account_msg(6, [order_msg("filled", "FILLED", executed_quantity="0.0001")])]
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
    stopped = account_msg(8, [order_msg("filled", "FILLED", executed_quantity="0.0001")],
                       [position_msg("closed", close_reason="stop_loss")],
                       [exit_msg("COMPLETED"), exit_msg("CANCELED", "take_profit", "27400")])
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


def test_flatten_gives_the_page_a_moment_to_redraw_after_vest_reports_the_close() -> None:
    r = Rig()
    r.form.ids, r.form.on_close = ["p1"], [CLOSED]
    r.form.counts["active-positions"] = 1
    r.form.after_close = threading.Timer(0.15, r.form.counts.update, ({"active-positions": 0},)).start
    r.trader.flatten()
    assert r.form.did == ["close p1"] and r.trader.halted is None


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
    r.form.on_cancel = [account_msg(8, [order_msg("cancelled", "CANCELLED", order_type="limit", price="27000")])]
    t = r.trader.limit("buy", D("0.0001"), D("27000"), sl=D("26900"))
    assert t.order is not None and t.order.status == "accepted"
    o = r.trader.cancel("o1")
    assert o is not None and o.status == "cancelled" and r.feed.state.open_orders() == []


LIMIT_FILLED = account_msg(8, [order_msg("filled", "FILLED", order_type="limit", price="27000", executed_quantity="0.0001")],
                        [position_msg("opened")], [exit_msg("ACTIVATED", trigger="26900")])


def test_a_limit_fill_is_confirmed_with_its_stop() -> None:
    r = resting_rig()
    t = r.trader.limit("buy", D("0.0001"), D("27000"), sl=D("26900"))
    assert r.trader.wait_filled(t, 0.05) is None
    r.form.say([LIMIT_FILLED])
    got = r.trader.wait_filled(t, 1)
    assert got is not None and got.position is not None and got.position.status == "opened"


def test_a_limit_that_fills_without_its_stop_is_closed() -> None:
    r = resting_rig()
    t = r.trader.limit("buy", D("0.0001"), D("27000"), sl=D("26900"))
    r.form.on_close = [CLOSED]
    r.form.say([_with(LIMIT_FILLED, order_intents=[exit_msg("CANCELED", trigger="26900")])])
    with pytest.raises(Halted):
        r.trader.wait_filled(t, 1)
    assert "close p1" in r.form.did


def test_a_cancel_works_with_a_stale_book_and_closes_what_filled_first() -> None:
    r = resting_rig()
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


@pytest.mark.parametrize("name", ["", "02", "Instant", "Account", "Account 0x", "02 Account 02"])
def test_the_account_must_be_named_in_full(name: str) -> None:
    with pytest.raises(ValueError, match="full name"):
        Limits(account=name, max_size=D("1"), max_loss=D("1"), max_leverage=10)


def test_an_evaluation_account_is_named_without_a_type() -> None:
    eval_limits = replace(LIMITS, account="Account 01")
    r = Rig(limits=eval_limits)
    r.form.shown = "01 Account 01"
    r.form.on_submit = [PLACED, FILLED]
    assert r.buy().order is not None
    r = Rig(limits=eval_limits)
    r.form.shown = "01 Account 01 Instant"
    with pytest.raises(Refused, match="Account 01"):
        r.buy()
    assert r.submitted() == 0


def test_a_resting_limit_without_a_stop_is_cancelled() -> None:
    r = Rig()
    r.form.on_submit = [_with(LIMIT_PLACED, order_intents=[]), LIMIT_RESTS]
    r.form.on_cancel = [account_msg(8, [order_msg("cancelled", "CANCELLED", order_type="limit", price="27000")])]
    with pytest.raises(Halted, match="stop isn't confirmed"):
        r.trader.limit("buy", D("0.0001"), D("27000"), sl=D("26900"))
    assert "cancel o1" in r.form.did


def test_an_order_in_a_status_vestpy_does_not_know_counts_as_open() -> None:
    r = Rig()
    hear(r.feed, account_msg(3, [order_msg("parked", "UPDATED", order_id="o7", order_type="limit", price="27000")]))
    with pytest.raises(Refused, match="the account feed shows an open position or order"):
        r.buy()
    r.form.on_cancel = [account_msg(5, [order_msg("cancelled", "CANCELLED", order_id="o7", order_type="limit", price="27000")])]
    r.trader.flatten()
    assert r.form.did == ["cancel o7"] and r.trader.halted is None


def test_undoing_an_entry_does_not_report_its_own_deliberate_halt_as_a_failure() -> None:
    r = Rig()
    r.form.on_submit = [_with(LIMIT_PLACED, order_intents=[]), LIMIT_RESTS]
    r.form.on_cancel, r.form.on_close = [LIMIT_FILLED], [CLOSED]  # it filled before the cancel
    with pytest.raises(Halted, match="stop isn't confirmed"):
        r.trader.limit("buy", D("0.0001"), D("27000"), sl=D("26900"))
    assert r.form.did[-2:] == ["cancel o1", "close p1"]
    assert any("filled before the cancel" in line for line in r.logs)
    assert not any("didn't work" in line for line in r.logs)


def test_a_stop_left_behind_after_a_close_halts() -> None:
    r = Rig()
    r.form.on_submit, r.form.on_close = [PLACED, FILLED], [_with(CLOSED, order_intents=[exit_msg("CANCELED")])]
    r.buy()
    with pytest.raises(Halted, match="still there"):
        r.trader.close("p1")


def test_a_message_for_another_account_breaks_the_feed() -> None:
    r = Rig()
    hear(r.feed, account_msg(2))
    hear(r.feed, _with(account_msg(4), account_id="other"))
    assert r.feed.problem() is not None and "different account" in (r.feed.problem() or "")


@pytest.mark.parametrize("change", [{"quantity": "x"}, {"quantity": "NaN"}, {"quantity": 1}, {"side": None}])
def test_an_account_message_that_does_not_fit_is_refused(change: dict[str, Any]) -> None:
    with pytest.raises(UnexpectedShape):
        parse_account(account_msg(4, [{**order_msg("pending", "PLACED"), **change}]))


def test_a_second_entry_waits_for_its_own_order_not_the_first_one() -> None:
    r = Rig()
    r.form.on_submit, r.form.on_close = [PLACED, FILLED], [CLOSED]
    r.buy()
    r.trader.close("p1")
    r.form.on_submit = [
        account_msg(10, [order_msg("filled", "FILLED", order_id="o3", position_id="p2", executed_quantity="0.0001")],
                 [position_msg("opened", position_id="p2")],
                 [exit_msg("ACTIVATED", position_id="p2", id="y1"),
                  exit_msg("ACTIVATED", "take_profit", "27400", position_id="p2", id="y2")])
    ]
    assert r.buy().order.order_id == "o3"


def test_an_earlier_entrys_order_sent_again_is_not_taken_for_the_new_one() -> None:
    r = Rig()
    r.form.on_submit, r.form.on_close = [PLACED, FILLED], [CLOSED]
    r.buy()
    r.trader.close("p1")
    r.form.on_submit = [
        account_msg(9, [order_msg("filled", "FILLED", executed_quantity="0.0001")]),  # o1 again, same side and size
        account_msg(10, [order_msg("filled", "FILLED", order_id="o3", position_id="p2", executed_quantity="0.0001")],
                 [position_msg("opened", position_id="p2")],
                 [exit_msg("ACTIVATED", position_id="p2", id="y1"),
                  exit_msg("ACTIVATED", "take_profit", "27400", position_id="p2", id="y2")]),
    ]
    assert r.buy().order.order_id == "o3" and r.trader.halted is None


def test_someone_elses_close_order_is_not_mistaken_for_the_entry() -> None:
    r = Rig()
    r.form.on_submit = [account_msg(3, [order_msg("filled", "FILLED", order_id="o9", side="sell",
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
    r = resting_rig()
    t = r.trader.limit("buy", D("0.0001"), D("27000"), sl=D("26900"))
    r.feed.ended("gone")
    with pytest.raises(Halted, match="limit order is out there"):
        r.trader.wait_filled(t, 2)


def test_an_error_after_a_limit_fills_halts(monkeypatch: pytest.MonkeyPatch) -> None:
    r = resting_rig()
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
    r = resting_rig()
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
        Trader(r.form, r.feed, LIMITS, GOLD, page_thread=r.page)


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


# Stop entries

AT_TRIGGER = book_msg("27219.5", "27220")  # a buy stop at 27220 fires on this ask


def _kinds(r: Rig, *names: str) -> list[str]:
    return [type(e).__name__ for e in r.events if type(e).__name__ in names]


@pytest.mark.parametrize(
    ("side", "bid", "ask", "fires"),
    [("buy", "27219.5", "27219.75", False), ("buy", "27219.5", "27220", True), ("buy", "27221", "27222", True),
     ("sell", "27200.25", "27201", False), ("sell", "27200", "27201", True), ("sell", "27198", "27199", True)],
)
def test_a_stop_fires_on_the_price_it_could_trade_at(side: Any, bid: str, ask: str, fires: bool) -> None:
    trigger = D("27220") if side == "buy" else D("27200")
    entry = Entry(side, D("0.0001"), D("1"), None, None, "FOK", trigger)
    assert reached(entry, TopOfBook("NDX-USD-PERP", None, bid, "1", ask, "1")) is fires


def test_a_stop_entry_fills_the_form_then_waits_and_is_sent_at_its_trigger() -> None:
    r = Rig()
    r.form.on_submit = [PLACED, FILLED]
    t = arm_stop(r)
    assert t.order is None and r.form.did == ["fill"]
    hear(r.feed, book_msg("27219", "27219.75"), "53.1")
    assert r.trader.wait_filled(t, 0.2) is None and r.submitted() == 0
    hear(r.feed, AT_TRIGGER, "53.1")
    got = r.trader.wait_filled(t, 2)
    assert got is not None and got.order is not None and got.order.status == "filled"
    assert r.form.did == ["fill", "submit buy"]
    assert _kinds(r, "Armed", "Triggered", "Sent", "Confirmed") == ["Armed", "Triggered", "Sent", "Confirmed"]


def test_a_stop_entry_never_fires_on_prices_it_cannot_trust() -> None:
    r = Rig()
    r.form.on_submit = [PLACED, FILLED]
    t = arm_stop(r)
    r.now += 60  # the account socket has been silent
    hear(r.feed, AT_TRIGGER, "53.1")
    assert r.trader.wait_filled(t, 0.2) is None and r.submitted() == 0
    hear(r.feed, account_msg(2))  # it speaks again, and the price is still there
    assert r.trader.wait_filled(t, 2) is not None and r.submitted() == 1


@pytest.mark.parametrize(("side", "trigger"), [("buy", "27213.5"), ("buy", "27200"), ("sell", "27212.5"), ("sell", "27300")])
def test_a_stop_entry_whose_trigger_was_already_reached_is_refused(side: Any, trigger: str) -> None:
    r = Rig()
    sl = D("27000") if side == "buy" else D("27500")
    with pytest.raises(Refused, match="already been reached"):
        r.trader.stop(side, D("0.0001"), D(trigger), sl=sl)
    assert r.form.did == []


@pytest.mark.parametrize(
    ("trigger", "sl", "size", "why"),
    [("27220", "27219.5", "0.0001", "wrong side of 27219"), ("27220", "26000", "0.001", "over the limit of"),
     ("27220.1", "27100", "0.0001", "positive multiple")],
)
def test_a_stop_entry_is_judged_as_if_the_book_were_at_its_trigger(trigger: str, sl: str, size: str, why: str) -> None:
    r = Rig()
    with pytest.raises(Refused, match=why):
        r.trader.stop("buy", D(size), D(trigger), sl=D(sl))
    assert r.form.did == []


def test_a_stop_limit_whose_limit_is_short_of_its_trigger_is_refused() -> None:
    r = Rig()
    with pytest.raises(Refused, match="at or past its trigger"):
        r.trader.stop_limit("buy", D("0.0001"), D("27220"), D("27219.75"), sl=D("27100"))


def _capped(status: str, event: str, seq: int, **kw: Any) -> dict[str, Any]:
    return account_msg(seq, [order_msg(status, event, order_type="limit", price="27220.5", time_in_force="GTC", **kw)])


def test_a_stop_limit_sends_a_limit_that_may_rest_and_is_confirmed_when_it_fills() -> None:
    r = Rig()
    r.form.on_submit = [_with(_capped("pending", "PLACED", 4), order_intents=[exit_msg("CREATED")]), _capped("accepted", "UPDATED", 6)]
    t = r.trader.stop_limit("buy", D("0.0001"), D("27220"), D("27220.5"), sl=D("27100"))
    hear(r.feed, AT_TRIGGER, "53.1")
    assert r.trader.wait_filled(t, 0.5) is None and r.submitted() == 1
    r.form.say([_with(_capped("filled", "FILLED", 8, executed_quantity="0.0001", execution_price="27220.25"),
                      positions=[position_msg("opened")], order_intents=[exit_msg("ACTIVATED")])])
    got = r.trader.wait_filled(t, 2)
    assert got is not None and got.order is not None and got.order.fill_price == D("27220.25")
    assert _kinds(r, "Confirmed") == ["Confirmed", "Confirmed"]  # resting with its stop waiting, then filled


def test_a_dry_run_stop_entry_triggers_and_sends_nothing() -> None:
    r = Rig(live=False)
    t = arm_stop(r)
    hear(r.feed, AT_TRIGGER, "53.1")
    got = r.trader.wait_filled(t, 2)
    assert got is not None and got.order is None and r.form.did == ["fill", "clear"]
    assert any("dry run, not sent" in line for line in r.logs)


def _resized(f: Fields) -> Fields:
    return replace(f, size=D("0.0037"))


AT_THE_TRIGGER: list[tuple[Callable[[Rig], object], str]] = [
    (lambda r: setattr(r.form, "shown", "01 Account 01 Primary"), "Account 01"),
    (lambda r: setattr(r.form, "tamper", _resized), "the form shows"),
    (lambda r: setattr(r.form, "enabled", False), "won't accept"),
    (lambda r: r.form.counts.update({"active-positions": 1}), "1 positions"),
    (lambda r: setattr(r.form, "left", D("0.01")), "account closes"),
]


@pytest.mark.parametrize(("change", "why"), AT_THE_TRIGGER)
def test_a_stop_entry_is_checked_again_at_its_trigger_and_dropped_if_anything_is_off(
    change: Callable[[Rig], object], why: str
) -> None:
    r = Rig()
    t = arm_stop(r)
    change(r)
    hear(r.feed, AT_TRIGGER, "53.1")
    with pytest.raises(Refused, match=why):
        r.trader.wait_filled(t, 2)
    assert r.submitted() == 0 and r.form.did[-1] == "clear" and r.trader.halted is None
    assert _kinds(r, "Disarmed") == ["Disarmed"]


def test_a_waiting_stop_entry_can_be_moved_and_fires_with_its_new_levels() -> None:
    r = Rig()
    exits = [exit_msg("ACTIVATED", trigger="27150"), exit_msg("ACTIVATED", "take_profit", "27450")]
    r.form.on_submit = [PLACED, _with(FILLED, order_intents=exits)]
    t = arm_stop(r)
    moved = r.trader.move(t, sl=D("27150"), tp=D("27450"))
    assert moved.number == t.number and r.form.did == ["fill", "fill"]
    hear(r.feed, AT_TRIGGER, "53.1")
    got = r.trader.wait_filled(t, 2)
    assert got is not None and got.entry.sl == D("27150") and got.entry.tp == D("27450")


def test_moving_to_levels_that_break_a_rule_keeps_the_old_ones() -> None:
    r = Rig()
    t = arm_stop(r)
    with pytest.raises(Refused, match="wrong side"):
        r.trader.move(t, sl=D("27300"))
    assert r.form.did == ["fill"]
    r.trader.drop(t)  # still armed until now


def test_dropping_a_waiting_stop_entry_clears_the_form_and_ends_the_wait() -> None:
    r = Rig()
    t = arm_stop(r)
    r.trader.drop(t)
    assert r.form.did == ["fill", "clear"]
    with pytest.raises(Refused, match="disarmed"):
        r.trader.wait_filled(t, 1)
    with pytest.raises(Refused, match="isn't working"):
        r.trader.drop(t)
    hear(r.feed, AT_TRIGGER, "53.1")
    time.sleep(0.2)
    assert r.submitted() == 0


STARTS: list[Callable[[Trader], object]] = [
    lambda tr: tr.market("buy", D("0.0001"), sl=D("27100")),
    lambda tr: tr.limit("buy", D("0.0001"), D("27000"), sl=D("26900")),
    lambda tr: tr.stop("buy", D("0.0001"), D("27230"), sl=D("27100")),
    lambda tr: tr.set_leverage(10),
]


@pytest.mark.parametrize("start", STARTS, ids=["market", "limit", "stop", "leverage"])
def test_nothing_else_starts_while_an_entry_is_working(start: Callable[[Trader], object]) -> None:
    r = Rig()
    arm_stop(r)
    with pytest.raises(Refused, match="already working"):
        start(r.trader)
    assert r.form.did == ["fill"]


def test_a_waiting_stop_entry_is_dropped_when_the_feed_breaks() -> None:
    r = Rig()
    t = arm_stop(r)
    r.feed.ended("gone")
    with pytest.raises(Refused, match="lost the tab"):
        r.trader.wait_filled(t, 2)
    assert r.trader.halted is None and r.form.did == ["fill", "clear"]


@pytest.mark.parametrize("leave", ["flatten", "leave"])
def test_flattening_or_leaving_drops_a_waiting_stop_entry(leave: str) -> None:
    r = Rig()
    t = arm_stop(r)
    getattr(r.trader, leave)()
    assert r.form.did == ["fill", "clear"]
    with pytest.raises(Refused, match="disarmed"):
        r.trader.wait_filled(t, 1)


def test_an_error_while_watching_halts_and_clears_the_form(monkeypatch: pytest.MonkeyPatch) -> None:
    r = Rig()
    t = arm_stop(r)

    def boom(*_a: object) -> bool:
        raise RuntimeError("boom")

    monkeypatch.setattr("vestpy.trade.trader.reached", boom)
    hear(r.feed, AT_TRIGGER, "53.1")
    with pytest.raises(Halted, match="boom"):
        r.trader.wait_filled(t, 2)
    assert r.form.did == ["fill", "clear"] and r.submitted() == 0


def test_a_click_refused_at_the_trigger_sends_nothing_and_does_not_halt() -> None:
    r = Rig()
    r.form.submit_error = FormError("the page won't accept the order")
    t = arm_stop(r)
    hear(r.feed, AT_TRIGGER, "53.1")
    with pytest.raises(Refused, match="won't accept"):
        r.trader.wait_filled(t, 2)
    assert r.trader.halted is None and r.form.did[-1] == "clear"


def test_no_answer_after_a_stop_entry_is_clicked_halts() -> None:
    r = Rig()
    t = arm_stop(r)
    hear(r.feed, AT_TRIGGER, "53.1")
    with pytest.raises(Halted, match="no such order appeared"):
        r.trader.wait_filled(t, 2)
    assert r.submitted() == 1


# Events


def _reported(*messages: dict[str, Any]) -> list[Event]:
    state, events = AccountState(), list[Event]()
    for m in messages:
        update = parse_account(m)
        events += reported(state, update)
        state.apply(update)
    return events


def test_vest_reports_each_change_once() -> None:
    names = [type(e).__name__ for e in _reported(PLACED, FILLED, FILLED, CLOSED, CLOSED)]
    assert names == ["OrderPlaced", "OrderFilled", "OrderPlaced", "OrderFilled", "PositionClosed"]


def test_an_entry_that_never_filled_ends_without_a_closed_position() -> None:
    assert [type(e).__name__ for e in _reported(PLACED, NOT_FILLED)] == ["OrderPlaced", "OrderEnded"]


def test_a_stop_hit_is_a_closed_position_with_its_reason() -> None:
    stopped = account_msg(8, [], [position_msg("closed", close_price="27100", close_reason="stop_loss")])
    closed = _reported(FILLED, stopped)[-1]
    assert isinstance(closed, PositionClosed) and closed.position.close_reason == "stop_loss"


def test_the_feed_hands_vest_events_to_the_listener() -> None:
    r = Rig()
    r.form.on_submit = [PLACED, FILLED]
    r.buy()
    assert _kinds(r, "OrderPlaced", "OrderFilled") == ["OrderPlaced", "OrderFilled"]


def test_a_listener_may_not_call_the_trader_and_a_broken_one_is_survived(capsys: pytest.CaptureFixture[str]) -> None:
    r = Rig(live=False)
    errors: list[str] = []

    def listener(event: Event) -> None:
        try:
            trader.market("buy", D("0.0001"), sl=D("27100"))
        except RuntimeError as e:
            errors.append(str(e))
        raise ValueError("listener bug")

    trader = Trader(r.form, r.feed, LIMITS, NQ, page_thread=r.page, emit=Emitter(listener))
    assert trader.market("buy", D("0.0001"), sl=D("27100")).order is None
    assert errors and "event listener" in errors[0]
    assert "listener bug" in capsys.readouterr().err


def test_disarmed_says_why() -> None:
    r = Rig()
    t = arm_stop(r)
    r.trader.drop(t)
    assert [str(e) for e in r.events if isinstance(e, Disarmed)] == [f"disarmed (dropped): {t}"]


# Found in review


def test_an_entry_whose_caller_gave_up_is_never_clicked(monkeypatch: pytest.MonkeyPatch) -> None:
    r = Rig()
    started, go = threading.Event(), threading.Event()
    fill = r.form.fill

    def slow_fill(entry: Entry, unit: str) -> None:
        started.set()
        go.wait(2)
        fill(entry, unit)

    monkeypatch.setattr(r.form, "fill", slow_fill)
    threading.Thread(target=lambda: started.wait(2) and os.kill(os.getpid(), signal.SIGINT)).start()
    with pytest.raises(KeyboardInterrupt):
        r.buy()  # Ctrl-C while the form fills
    go.set()
    r.page.run(lambda: None)  # the abandoned job has finished
    assert r.submitted() == 0 and r.form.did[-1] == "clear"
    assert any("stopped waiting" in line for line in r.logs)


def test_after_leaving_nothing_new_starts_and_waits_end() -> None:
    r = resting_rig()
    t = r.trader.limit("buy", D("0.0001"), D("27000"), sl=D("26900"))
    r.trader.leave()
    with pytest.raises(Refused, match="has left"):
        arm_stop(r)
    with pytest.raises(RuntimeError, match="left before"):
        r.trader.wait_filled(t, 5)


def test_a_silent_account_socket_while_a_limit_rests_halts() -> None:
    r = resting_rig()
    t = r.trader.limit("buy", D("0.0001"), D("27000"), sl=D("26900"))
    r.now += 60
    with pytest.raises(Halted, match="silent"):
        r.trader.wait_filled(t, 2)


def test_a_resting_limit_that_blips_out_of_accepted_is_still_watched() -> None:
    r = resting_rig()
    t = r.trader.limit("buy", D("0.0001"), D("27000"), sl=D("26900"))
    r.form.say([account_msg(7, [order_msg("pending", "UPDATED", order_type="limit", price="27000")])])
    time.sleep(0.1)
    r.form.say([LIMIT_RESTS])
    assert r.trader.wait_filled(t, 0.5) is None
    r.form.say([LIMIT_FILLED])
    got = r.trader.wait_filled(t, 2)
    assert got is not None and got.order is not None and got.order.status == "filled"


def test_vest_events_are_heard_before_anyone_can_read_the_change() -> None:
    read_meanwhile: list[bool] = []

    def listener(event: Event) -> None:
        if isinstance(event, OrderFilled):
            read = threading.Event()
            threading.Thread(target=lambda: r.feed.look(read.set)).start()
            read_meanwhile.append(read.wait(0.1))

    r = Rig(listener=listener)
    hear(r.feed, PLACED)
    hear(r.feed, FILLED)
    assert read_meanwhile == [False]  # so the trader can't act on a fill before the listener hears it


def test_a_trigger_reached_while_the_form_fills_fires_instead_of_being_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    r = Rig()
    r.form.on_submit = [PLACED, FILLED]
    fill = r.form.fill

    def fill_as_the_price_moves(entry: Entry, unit: str) -> None:
        hear(r.feed, AT_TRIGGER, "53.1")
        fill(entry, unit)

    monkeypatch.setattr(r.form, "fill", fill_as_the_price_moves)
    t = arm_stop(r)
    assert r.trader.wait_filled(t, 2) is not None and r.submitted() == 1


def test_dropping_a_triggered_stop_limit_that_rests_cancels_its_order() -> None:
    r = Rig()
    r.form.on_submit = [_with(_capped("pending", "PLACED", 4), order_intents=[exit_msg("CREATED")]), _capped("accepted", "UPDATED", 6)]
    r.form.on_cancel = [_capped("cancelled", "CANCELLED", 8)]
    t = r.trader.stop_limit("buy", D("0.0001"), D("27220"), D("27220.5"), sl=D("27100"))
    hear(r.feed, AT_TRIGGER, "53.1")
    assert r.trader.wait_filled(t, 0.5) is None
    r.trader.drop(t)
    with pytest.raises(Rejected, match="cancelled"):
        r.trader.wait_filled(t, 1)
    assert "cancel o1" in r.form.did


def test_keep_part_is_only_for_limits() -> None:
    with pytest.raises(ValueError, match="limit orders"):
        Entry("buy", D("0.0001"), D("27100"), None, None, "FOK", keep_part=True)


def test_a_gtc_limit_may_fill_on_arrival() -> None:
    r = Rig()
    placed = _with(account_msg(4, [order_msg("pending", "PLACED", order_type="limit", price="27214", time_in_force="GTC")]),
                   order_intents=[exit_msg("CREATED")])
    filled = _with(account_msg(6, [order_msg("filled", "FILLED", order_type="limit", price="27214", time_in_force="GTC",
                                             executed_quantity="0.0001", execution_price="27213.5")]),
                   positions=[position_msg("opened")], order_intents=[exit_msg("ACTIVATED")])
    r.form.on_submit = [placed, filled]
    t = r.trader.limit("buy", D("0.0001"), D("27214"), sl=D("27100"), tif="GTC")
    assert t.order is not None and t.order.status == "filled" and r.trader.working is None


_PLACED_CAPPED = _with(_capped("pending", "PLACED", 4), order_intents=[exit_msg("CREATED")])


def _part(status: str, event: str, seq: int, stop: str = "ACTIVATED") -> dict[str, Any]:
    return _with(_capped(status, event, seq, executed_quantity="0.00005", execution_price="27220.25"),
                 positions=[position_msg("opened", quantity="0.00005")], order_intents=[exit_msg(stop)])


def test_a_stop_limit_that_keeps_a_part_fill_cancels_the_rest_and_keeps_the_part() -> None:
    r = Rig()
    r.form.on_submit = [_PLACED_CAPPED, _part("accepted", "UPDATED", 6)]
    r.form.on_cancel = [_part("cancelled", "CANCELLED", 8)]
    t = r.trader.stop_limit("buy", D("0.0001"), D("27220"), D("27220.5"), sl=D("27100"), keep_part=True)
    hear(r.feed, AT_TRIGGER, "53.1")
    got = r.trader.wait_filled(t, 2)
    assert got is not None and got.order is not None and got.order.executed == D("0.00005")
    assert "cancel o1" in r.form.did and not any(d.startswith("close") for d in r.form.did)
    assert r.trader.halted is None and r.trader.working is None


def test_a_part_fill_is_still_closed_without_keep_part() -> None:
    r = Rig()
    r.form.on_submit = [_PLACED_CAPPED, _part("accepted", "UPDATED", 6)]
    r.form.on_cancel, r.form.on_close = [_part("cancelled", "CANCELLED", 8)], [CLOSED]
    t = r.trader.stop_limit("buy", D("0.0001"), D("27220"), D("27220.5"), sl=D("27100"))
    hear(r.feed, AT_TRIGGER, "53.1")
    with pytest.raises(Halted):
        r.trader.wait_filled(t, 2)
    assert "close p1" in r.form.did


def test_a_kept_part_whose_stop_is_not_active_is_closed() -> None:
    r = Rig()
    r.form.on_submit = [_PLACED_CAPPED, _part("accepted", "UPDATED", 6, stop="CREATED")]
    r.form.on_cancel, r.form.on_close = [_part("cancelled", "CANCELLED", 8, stop="CREATED")], [CLOSED]
    t = r.trader.stop_limit("buy", D("0.0001"), D("27220"), D("27220.5"), sl=D("27100"), keep_part=True)
    hear(r.feed, AT_TRIGGER, "53.1")
    with pytest.raises(Halted, match="stop isn't confirmed"):
        r.trader.wait_filled(t, 2)
    assert "close p1" in r.form.did


def test_dropping_a_resting_limit_that_kept_a_part_keeps_what_filled() -> None:
    r = Rig()
    r.form.on_submit = [_PLACED_CAPPED, _capped("accepted", "UPDATED", 6)]
    r.form.on_cancel = [_part("cancelled", "CANCELLED", 8)]
    t = r.trader.stop_limit("buy", D("0.0001"), D("27220"), D("27220.5"), sl=D("27100"), keep_part=True)
    hear(r.feed, AT_TRIGGER, "53.1")
    assert r.trader.wait_filled(t, 0.5) is None
    r.trader.drop(t)
    got = r.trader.wait_filled(t, 1)
    assert got is not None and got.order is not None and got.order.executed == D("0.00005")
    assert not any(d.startswith("close") for d in r.form.did) and r.trader.halted is None


def test_dropping_a_resting_limit_without_keep_part_still_closes_what_filled() -> None:
    r = Rig()
    r.form.on_submit = [_PLACED_CAPPED, _capped("accepted", "UPDATED", 6)]
    r.form.on_cancel, r.form.on_close = [_part("cancelled", "CANCELLED", 8)], [CLOSED]
    t = r.trader.stop_limit("buy", D("0.0001"), D("27220"), D("27220.5"), sl=D("27100"))
    hear(r.feed, AT_TRIGGER, "53.1")
    assert r.trader.wait_filled(t, 0.5) is None
    with pytest.raises(Halted, match="filled before the cancel"):
        r.trader.drop(t)
    assert "close p1" in r.form.did


def _maker(status: str, event: str, seq: int, **kw: Any) -> dict[str, Any]:
    return account_msg(seq, [order_msg(status, event, order_type="limit", price="27213", time_in_force="ALO", **kw)])


_MAKER_PLACED = _with(_maker("pending", "PLACED", 4), order_intents=[exit_msg("CREATED"), exit_msg("CREATED", "take_profit", "27400")])
_MARKET_PLACED = _with(PLACED, orders=[order_msg("pending", "PLACED", order_id="o2")])
_MARKET_FILLED = _with(FILLED, orders=[order_msg("filled", "FILLED", order_id="o2", executed_quantity="0.0001",
                                                 execution_price="27213.5", fee="0.000069")])


def _maker_rig() -> Rig:
    r = Rig()
    r.form.on_submit = [_MAKER_PLACED, _maker("accepted", "UPDATED", 6)]
    return r


def test_maker_first_rests_a_post_only_limit_on_our_side_of_the_mid() -> None:
    r = _maker_rig()
    t = r.trader.maker_first("buy", D("0.0001"), sl=D("27100"), tp=D("27400"), wait_s=15)
    assert t.entry.price == D("27213") and t.entry.tif == "ALO" and t.entry.keep_part
    assert t.order is not None and t.order.resting and r.trader.working is not None


def test_a_maker_limit_that_fills_is_the_entry() -> None:
    r = _maker_rig()
    t = r.trader.maker_first("buy", D("0.0001"), sl=D("27100"), tp=D("27400"), wait_s=15)
    r.form.say([_with(_maker("filled", "FILLED", 8, executed_quantity="0.0001", execution_price="27213"),
                      positions=[position_msg("opened")],
                      order_intents=[exit_msg("ACTIVATED"), exit_msg("ACTIVATED", "take_profit", "27400")])])
    got = r.trader.wait_filled(t, 2)
    assert got is not None and got.order is not None and got.order.fill_price == D("27213")
    assert r.submitted() == 1


def test_a_maker_limit_unfilled_at_the_deadline_is_cancelled_and_sent_at_market() -> None:
    r = _maker_rig()
    t = r.trader.maker_first("buy", D("0.0001"), sl=D("27100"), tp=D("27400"), wait_s=15)
    r.form.on_cancel = [_maker("cancelled", "CANCELLED", 7)]
    r.form.on_submit = [_MARKET_PLACED, _MARKET_FILLED]
    r.now += 16
    hear(r.feed, book_msg(), "53.1")
    got = r.trader.wait_filled(t, 3)
    assert got is not None and got.number == t.number and got.order is not None
    assert (got.order.order_id, got.entry.price, got.entry.tif) == ("o2", None, "FOK")
    assert "cancel o1" in r.form.did and r.submitted() == 2


def test_a_maker_limit_part_filled_keeps_the_part_and_sends_nothing_more() -> None:
    r = _maker_rig()
    t = r.trader.maker_first("buy", D("0.0001"), sl=D("27100"), tp=D("27400"), wait_s=15)
    part = _with(_maker("accepted", "UPDATED", 8, executed_quantity="0.00005", execution_price="27213"),
                 positions=[position_msg("opened", quantity="0.00005")],
                 order_intents=[exit_msg("ACTIVATED"), exit_msg("ACTIVATED", "take_profit", "27400")])
    r.form.on_cancel = [_with(part, orders=[order_msg("cancelled", "CANCELLED", order_type="limit", price="27213",
                                                      time_in_force="ALO", executed_quantity="0.00005")])]
    r.form.say([part])
    got = r.trader.wait_filled(t, 2)
    assert got is not None and got.order is not None and got.order.executed == D("0.00005")
    assert r.submitted() == 1 and r.trader.halted is None


def test_a_maker_limit_that_cannot_rest_goes_to_market_at_once() -> None:
    r = Rig()
    rejected = _with(_maker("rejected", "REJECTED", 4), order_intents=[])
    replies = [[rejected], [_MARKET_PLACED, _MARKET_FILLED]]
    real_submit = r.form.submit

    def submit(side: str) -> None:
        r.form.on_submit = replies.pop(0)
        real_submit(side)

    r.form.submit = submit  # type: ignore[method-assign]
    t = r.trader.maker_first("buy", D("0.0001"), sl=D("27100"), tp=D("27400"), wait_s=15)
    assert t.order is not None and t.order.order_id == "o2" and t.entry.price is None
    assert any("didn't rest" in line for line in r.logs)


def _open_position(r: Rig) -> None:
    r.form.on_submit = [PLACED, FILLED]
    r.buy()


_TARGET_RESTS = account_msg(10, [order_msg("accepted", "UPDATED", order_id="o3", order_type="limit", side="sell",
                                           price="27400", time_in_force="GTC",
                                           position_order_type="POSITION_ORDER_TYPE_REDUCE")])


def test_a_target_limit_rests_reduce_only_for_the_whole_position() -> None:
    r = Rig()
    _open_position(r)
    r.form.on_submit = [_TARGET_RESTS]
    order = r.trader.target_limit("p1", D("27400"))
    assert order is not None and (order.order_id, order.status, order.opening) == ("o3", "accepted", False)
    assert "fill_exit 0.0001 at 27400" in r.form.did and r.form.did[-1] == "submit sell"


def test_a_target_limit_needs_an_open_position() -> None:
    r = Rig()
    with pytest.raises(Refused, match="isn't open"):
        r.trader.target_limit("p1", D("27400"))


def test_a_dry_run_target_limit_sends_nothing() -> None:
    r = Rig(live=False)
    hear(r.feed, account_msg(6, [], [position_msg("opened")]))
    assert r.trader.target_limit("p1", D("27400")) is None
    assert r.submitted() == 0


def test_cancelling_a_part_filled_exit_keeps_what_it_closed() -> None:
    r = Rig()
    _open_position(r)
    r.form.on_submit = [_TARGET_RESTS]
    r.trader.target_limit("p1", D("27400"))
    r.form.on_cancel = [account_msg(12, [order_msg("cancelled", "CANCELLED", order_id="o3", order_type="limit", side="sell",
                                                   price="27400", time_in_force="GTC", executed_quantity="0.00005",
                                                   position_order_type="POSITION_ORDER_TYPE_REDUCE")])]
    order = r.trader.cancel("o3")
    assert order is not None and order.executed == D("0.00005")
    assert not any(d.startswith("close") for d in r.form.did) and r.trader.halted is None


def test_cancelling_an_exit_that_already_ended_presses_nothing() -> None:
    r = Rig()
    _open_position(r)
    r.form.on_submit = [_TARGET_RESTS]
    r.trader.target_limit("p1", D("27400"))
    hear(r.feed, account_msg(12, [order_msg("cancelled", "CANCELLED", order_id="o3", order_type="limit", side="sell",
                                            price="27400", time_in_force="GTC",
                                            position_order_type="POSITION_ORDER_TYPE_REDUCE")]))
    assert r.form.until(lambda: r.feed.state.orders["o3"].ended)
    order = r.trader.cancel("o3")
    assert order is not None and order.status == "cancelled" and "cancel o3" not in r.form.did

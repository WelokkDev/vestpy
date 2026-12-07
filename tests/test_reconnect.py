"""The page reconnecting its account socket: the feed waits, then checks the account against
what Vest lists, in the order the page does it."""

from __future__ import annotations

import itertools
import json
import time
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from typing import Any

import pytest
from rig import FILLED, PLACED, PRIVATE, Rig, arm_stop, book_msg, hear

from vestpy.trade import Entry, Halted, Passed, Refused
from vestpy.trade.events import Disarmed, Resynced, StillArmed, Triggered
from vestpy.trade.feed import RECONNECT_S
from vestpy.trade.form import FormError
from vestpy.trade.resync import GONE, listed_positions, resting_orders

GATEWAY = "https://api-gateway.hz.vestmarkets.com"
FLAT = {"positions": None}
NO_ORDERS = {"orders": None}
REQUESTS = itertools.count(1)


def held(sl: str = "27100", tp: str = "27400", status: str = "awaiting", pnl: str = "0", fee: str = "0.000069",
         account: str = "acct") -> dict[str, Any]:
    """p1 as `/v3/positions/opened` lists it once the rig's FILLED buy is in (shape as captured)."""

    def exit_(kind: str, trigger: str) -> dict[str, Any]:
        return {"id": f"x-{kind}", "triggerPrice": f"{trigger}.000000000", "sizeMode": "full_position",
                "executionType": "market", "status": status, "createdAt": 1, "updatedAt": 1}

    return {"positions": [{
        "positionId": "p1", "accountId": account, "accountType": 3, "symbol": "NDX-USD-PERP", "side": "long",
        "quantity": "0.0001", "openPrice": "27213.500000000", "closePrice": "0", "openDate": 1, "pnl": pnl,
        "fee": fee, "funding": "0", "collateral": "0.27", "leverage": "10", "createdAt": 1, "updatedAt": 1,
        "stopLosses": [exit_("stop_loss", sl)], "takeProfits": [exit_("take_profit", tp)],
        "stopLossHistory": [], "takeProfitHistory": [], "orders": [],
    }]}


class Chrome:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def send(self, method: str, params: dict[str, object] | None = None) -> int:
        self.sent.append(method)
        return len(self.sent)

    def recv(self) -> dict[str, object] | None:
        return None

    def close(self) -> None:
        pass


def ask(r: Rig, path: str) -> str:
    """The page asks Vest for `path`."""
    if not isinstance(r.feed.session, Chrome):
        r.feed.session = Chrome()
    request = f"rq{next(REQUESTS)}"
    r.feed.received({"method": "Network.requestWillBeSent",
                     "params": {"requestId": request, "request": {"method": "GET", "url": f"{GATEWAY}{path}"}}})
    return request


def answer(r: Rig, request: str, body: object, status: int = 200) -> None:
    """Vest answers, and Chrome hands the body back if the feed asks for it."""
    chrome = r.feed.session
    assert isinstance(chrome, Chrome)
    r.feed.received({"method": "Network.responseReceived", "params": {"requestId": request, "response": {"status": status}}})
    before = len(chrome.sent)
    r.feed.received({"method": "Network.loadingFinished", "params": {"requestId": request}})
    if len(chrome.sent) > before:
        text = body if isinstance(body, str) else json.dumps(body)
        r.feed.received({"id": len(chrome.sent), "result": {"body": text, "base64Encoded": False}})


def reload(r: Rig, path: str, body: object, status: int = 200) -> None:
    answer(r, ask(r, path), body, status)


def reloads(r: Rig, positions: object = FLAT, orders: object = NO_ORDERS) -> None:
    reload(r, "/v3/positions/opened", positions)
    reload(r, "/v3/positions/opened-orders", orders)


def socket(r: Rig, request: str, *, opened: bool) -> None:
    if opened:
        r.feed.received({"method": "Network.webSocketCreated",
                         "params": {"requestId": request, "url": "wss://ws.hz.vestmarkets.com/ws/private"}})
    else:
        r.feed.received({"method": "Network.webSocketClosed", "params": {"requestId": request}})


def holding() -> Rig:
    r = Rig()
    r.form.on_submit = [PLACED, FILLED]
    r.buy()
    return r


def until(done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not done() and time.monotonic() < deadline:
        time.sleep(0.01)


def told(r: Rig) -> list[str]:
    return [str(e) for e in r.events if isinstance(e, Resynced)]


def test_the_wifi_drill_order_waits_through_failed_tries_then_carries_on() -> None:
    r = Rig()
    socket(r, "9.1", opened=True)  # the page notices first: a try while the old socket is still open
    socket(r, "9.1", opened=False)
    socket(r, PRIVATE, opened=False)  # the old socket is reported closed only later
    h = r.trader.health()
    assert (h.state, h.codes) == ("waiting", ("reconnecting",)) and "lost its account socket" in h.why
    socket(r, "9.2", opened=True)
    socket(r, "9.2", opened=False)
    r.now += 90
    hear(r.feed, book_msg(), "53.1")
    assert r.trader.health().codes == ("reconnecting",)  # not account_quiet as well
    socket(r, "9.3", opened=True)  # this one stays open
    assert "checking the account" in r.trader.health().why
    reloads(r)
    assert not r.feed.reconnecting and r.trader.health().state == "ready"
    assert told(r) == ["account socket back after 90 s: Vest lists the account as vestpy had it"]


def test_reloads_from_before_a_socket_is_back_dont_count() -> None:
    r = Rig()
    socket(r, PRIVATE, opened=False)
    reloads(r)  # would fail while offline anyway
    socket(r, "9.1", opened=True)
    assert r.feed.reconnecting
    reloads(r)
    assert not r.feed.reconnecting


def test_a_position_still_listed_with_its_stop_and_target_carries_on() -> None:
    r = holding()
    socket(r, PRIVATE, opened=False)
    socket(r, "9.1", opened=True)
    reloads(r, held())
    assert not r.feed.reconnecting and [p.position_id for p in r.feed.state.open_positions()] == ["p1"]
    assert told(r) == ["account socket back after 0 s: Vest lists the account as vestpy had it"]


def test_a_position_gone_while_disconnected_is_closed_once_two_reloads_agree() -> None:
    r = holding()
    socket(r, PRIVATE, opened=False)
    socket(r, "9.1", opened=True)
    reloads(r, FLAT)
    assert r.feed.reconnecting  # a fill can land between a reload and its message: look again
    reloads(r, FLAT)
    until(lambda: not r.feed.reconnecting)  # once the trader has seen the page still shows its account
    assert r.feed.state.positions["p1"].close_reason == GONE
    assert told(r) == ["account socket back after 0 s; closed while disconnected: p1"]
    assert r.trader.health().state == "ready"


def test_a_difference_the_next_reload_doesnt_show_is_not_believed() -> None:
    r = holding()
    socket(r, PRIVATE, opened=False)
    socket(r, "9.1", opened=True)
    reloads(r, FLAT)
    reloads(r, held())
    assert not r.feed.reconnecting and r.feed.state.positions["p1"].open
    assert told(r) == ["account socket back after 0 s: Vest lists the account as vestpy had it"]


def test_a_position_vestpy_never_saw_is_taken_in_and_told() -> None:
    r = Rig()
    socket(r, PRIVATE, opened=False)
    socket(r, "9.1", opened=True)
    reloads(r, held())
    reloads(r, held())
    until(lambda: not r.feed.reconnecting)
    assert [p.position_id for p in r.feed.state.open_positions()] == ["p1"]
    assert {e.exit_id for e in r.feed.state.exits_of("p1")} == {"x-stop_loss", "x-take_profit"}
    assert told(r) == ["account socket back after 0 s; found open: p1 long 0.0001"]


@pytest.mark.parametrize(
    ("positions", "orders", "why"),
    [
        (held(sl="27050"), NO_ORDERS, "p1's stop or target isn't what vestpy saw confirmed"),
        (held(status="triggered"), NO_ORDERS, "p1's stop or target isn't what vestpy saw confirmed"),
        (held(), {"orders": [{"order_id": "o9"}]}, "an order rests on Vest"),
    ],
    ids=["stop moved", "stop triggered", "resting order"],
)
def test_what_doesnt_add_up_twice_breaks_the_feed(positions: object, orders: object, why: str) -> None:
    r = holding()
    socket(r, PRIVATE, opened=False)
    socket(r, "9.1", opened=True)
    reloads(r, positions, orders)
    assert r.feed.broken is None
    reloads(r, positions, orders)
    assert r.feed.broken is not None and why in r.feed.broken
    assert r.trader.health().state == "broken"


def test_no_socket_back_within_the_limit_breaks_the_feed() -> None:
    r = Rig()
    socket(r, PRIVATE, opened=False)
    r.now += RECONNECT_S + 1
    r.feed.idle(Chrome())
    assert r.feed.broken == "the page didn't get its account socket back within 5 min"


def test_while_reconnecting_nothing_is_done_and_an_armed_stop_waits() -> None:
    r = holding()
    armed = Rig()
    t = arm_stop(armed)
    socket(armed, PRIVATE, opened=False)
    time.sleep(0.2)  # the watch has had its turns
    assert armed.trader.working == t and not [e for e in armed.events if isinstance(e, Disarmed)]
    assert armed.trader.health().working == t

    socket(r, PRIVATE, opened=False)
    for act in (lambda: r.trader.close("p1"), r.trader.flatten, lambda: r.trader.cancel("o1"), r.buy):
        with pytest.raises(Refused, match="reconnecting|lost its account socket"):
            act()
    assert r.form.did.count("close p1") == 0 and r.submitted() == 1


def test_the_reloads_read_as_captured() -> None:
    [p] = listed_positions(json.dumps(held()))
    assert (p.position.position_id, p.position.side, str(p.position.quantity), p.waiting) == ("p1", "long", "0.0001", True)
    assert sorted((e.kind, str(e.trigger)) for e in p.exits) == [("stop_loss", "27100.000000000"), ("take_profit", "27400.000000000")]
    assert listed_positions(json.dumps(FLAT)) == [] and resting_orders(json.dumps(NO_ORDERS)) == 0


def test_once_broken_a_close_is_still_clicked_as_before() -> None:
    r = holding()
    socket(r, PRIVATE, opened=False)
    r.now += RECONNECT_S + 1
    r.feed.idle(Chrome())
    assert r.feed.broken is not None and not r.feed.reconnecting
    with pytest.raises(Halted, match="wasn't confirmed"):
        r.trader.close("p1")
    assert "close p1" in r.form.did


def test_an_error_answer_is_never_taken_for_an_empty_account() -> None:
    r = holding()
    socket(r, PRIVATE, opened=False)
    socket(r, "9.1", opened=True)
    for _ in range(2):
        reload(r, "/v3/positions/opened", {"message": "Unauthorized"}, status=401)
        reload(r, "/v3/positions/opened-orders", {"message": "Unauthorized"}, status=401)
    reload(r, "/v3/positions/opened", "<html>502 Bad Gateway</html>", status=502)
    assert r.feed.reconnecting and r.feed.broken is None and r.feed.state.positions["p1"].open
    reloads(r, held())
    assert not r.feed.reconnecting and r.feed.state.positions["p1"].open


def test_a_2xx_reload_without_its_field_breaks_the_feed() -> None:
    r = Rig()
    socket(r, PRIVATE, opened=False)
    socket(r, "9.1", opened=True)
    reload(r, "/v3/positions/opened", {"message": "ok"})
    assert r.feed.broken is not None and "no positions field" in r.feed.broken


def test_a_reload_asked_under_an_earlier_try_doesnt_count() -> None:
    r = Rig()
    socket(r, PRIVATE, opened=False)
    socket(r, "9.1", opened=True)
    positions, orders = ask(r, "/v3/positions/opened"), ask(r, "/v3/positions/opened-orders")
    socket(r, "9.1", opened=False)
    socket(r, "9.2", opened=True)
    answer(r, positions, FLAT)
    answer(r, orders, NO_ORDERS)
    assert r.feed.reconnecting
    reloads(r)
    assert not r.feed.reconnecting


def test_a_difference_seen_under_an_earlier_try_isnt_counted_twice() -> None:
    r = holding()
    socket(r, PRIVATE, opened=False)
    socket(r, "9.1", opened=True)
    reloads(r, FLAT)
    socket(r, "9.1", opened=False)
    socket(r, "9.2", opened=True)
    reloads(r, FLAT)
    assert r.feed.reconnecting and r.feed.state.positions["p1"].open
    reloads(r, FLAT)
    until(lambda: not r.feed.reconnecting)
    assert r.feed.state.positions["p1"].close_reason == GONE


def test_a_reconnect_closes_nothing_while_the_page_shows_another_account() -> None:
    r = holding()
    r.form.shown = "01 Account 01 Silver"  # the tab switched to the eval while the socket was down
    socket(r, PRIVATE, opened=False)
    socket(r, "9.1", opened=True)
    reloads(r, FLAT)
    reloads(r, FLAT)  # the eval is flat: by itself that would read as p1 closed
    until(lambda: r.feed.broken is not None)
    assert r.feed.broken is not None and "the page shows '01 Account 01 Silver', not 'Account 02 Instant'" in r.feed.broken
    assert r.feed.state.positions["p1"].open and told(r) == []


def test_a_reload_of_another_account_s_positions_breaks_the_feed() -> None:
    r = holding()
    socket(r, PRIVATE, opened=False)
    socket(r, "9.1", opened=True)
    reloads(r, held(account="another"))
    reloads(r, held(account="another"))
    assert r.feed.broken is not None and "another account's positions" in r.feed.broken


def test_a_position_found_twice_counts_though_its_pnl_and_fee_moved() -> None:
    r = Rig()
    socket(r, PRIVATE, opened=False)
    socket(r, "9.1", opened=True)
    reloads(r, held(pnl="0", fee="0.000069"))
    reloads(r, held(pnl="0.41", fee="0.000102"))
    until(lambda: not r.feed.reconnecting)
    assert r.feed.state.positions["p1"].pnl == Decimal("0.41")  # the latest reload's


def back(r: Rig, bid: str, ask: str, *, then: Callable[[], None] = lambda: None) -> None:
    """The page loses its account socket for a minute, gets one back, the account checks out,
    then `then`, and a fresh bid/ask comes."""
    socket(r, PRIVATE, opened=False)
    r.now += 60
    socket(r, "9.1", opened=True)
    reloads(r, FLAT)
    then()
    hear(r.feed, book_msg(bid, ask), "53.1")


def disarmed(r: Rig) -> list[str]:
    return [e.why for e in r.events if isinstance(e, Disarmed)]


def test_a_stop_still_short_of_its_trigger_after_a_reconnect_stays_armed_and_fires_later() -> None:
    r = Rig()
    r.form.on_submit = [PLACED, FILLED]
    t = arm_stop(r)
    back(r, "27214", "27215")
    until(lambda: any(isinstance(e, StillArmed) for e in r.events))
    [kept] = [e for e in r.events if isinstance(e, StillArmed)]
    assert kept.price == "27215" and kept.ticket.number == t.number and r.trader.working is not None
    assert r.form.did.count("fill") == 1  # its form was still filled
    hear(r.feed, book_msg("27219.5", "27220"), "53.1")
    got = r.trader.wait_filled(t, 2)
    assert got is not None and got.order is not None and r.submitted() == 1 and disarmed(r) == []


def test_a_stop_whose_trigger_was_passed_while_disconnected_is_dropped_never_sent_late() -> None:
    r = Rig()
    t = arm_stop(r)
    back(r, "27224.5", "27225")
    with pytest.raises(Passed, match="passed its trigger while the page was disconnected: 27225 now, trigger 27220"):
        r.trader.wait_filled(t, 2)
    assert r.submitted() == 0 and r.trader.working is None
    assert not [e for e in r.events if isinstance(e, (Triggered, StillArmed))]


def test_a_price_at_the_trigger_heard_while_the_account_is_checked_never_fires_it() -> None:
    r = Rig()
    t = arm_stop(r)
    socket(r, PRIVATE, opened=False)  # the account socket only: prices keep coming
    hear(r.feed, book_msg("27219.5", "27220"), "53.1")
    time.sleep(0.2)
    assert r.submitted() == 0 and r.trader.working == t
    socket(r, "9.1", opened=True)
    reloads(r, FLAT)
    with pytest.raises(Passed):
        r.trader.wait_filled(t, 2)
    assert r.submitted() == 0


def test_a_stop_whose_form_the_page_lost_is_filled_again() -> None:
    r = Rig()
    t = arm_stop(r)
    fields = r.form.fields
    assert fields is not None

    def page_reloaded() -> None:
        r.form.fields = replace(fields, size=None)

    back(r, "27214", "27215", then=page_reloaded)
    until(lambda: any(isinstance(e, StillArmed) for e in r.events))
    assert r.form.did.count("fill") == 2 and r.trader.working is not None and r.trader.working.number == t.number
    assert r.form.fields is not None and r.form.fields.size == t.entry.size


def test_a_stop_whose_form_cant_be_filled_again_is_dropped() -> None:
    r = Rig()
    t = arm_stop(r)
    fields = r.form.fields
    assert fields is not None

    def refuse(_entry: object, _unit: str) -> None:
        raise FormError("expected one 'size-input' on the page, found 0")

    def page_broke() -> None:
        r.form.fields = replace(fields, size=None)
        r.form.fill = refuse  # type: ignore[method-assign]

    back(r, "27214", "27215", then=page_broke)
    with pytest.raises(Refused, match="its form couldn't be filled again after the reconnect"):
        r.trader.wait_filled(t, 2)
    assert r.submitted() == 0


def test_an_armed_stop_is_dropped_when_the_page_never_gets_its_socket_back() -> None:
    r = Rig()
    t = arm_stop(r)
    socket(r, PRIVATE, opened=False)
    r.now += RECONNECT_S + 1
    r.feed.idle(Chrome())
    with pytest.raises(Refused, match="didn't get its account socket back"):
        r.trader.wait_filled(t, 2)


def test_a_reconnect_before_a_stop_was_armed_is_never_held_against_it() -> None:
    r = Rig()
    r.form.on_submit = [PLACED, FILLED]
    back(r, "27214", "27215")  # the page reconnected while flat
    until(lambda: r.feed.resyncs == 1 and r.trader.health().state == "ready")
    fill = r.form.fill

    def fill_as_the_price_gets_there(entry: Entry, unit: str) -> None:
        fill(entry, unit)
        hear(r.feed, book_msg("27219.5", "27220"), "53.1")  # reached while the form fills: it fires next

    r.form.fill = fill_as_the_price_gets_there  # type: ignore[method-assign]
    t = arm_stop(r)
    got = r.trader.wait_filled(t, 2)
    assert got is not None and got.order is not None and r.submitted() == 1
    assert not [e for e in r.events if isinstance(e, StillArmed)]

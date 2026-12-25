"""examples/: VestBroker and the bracket bot, on a real Trader over the rig's fake form."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from decimal import Decimal
from typing import Any

import pytest
from bracket_bot import BreakoutBot, _broken, levels  # pyright: ignore[reportPrivateUsage]
from rig import (
    CLOSED,
    FILLED,
    NOT_FILLED,
    PLACED,
    PRIVATE,
    Rig,
    account_msg,
    book_msg,
    exit_msg,
    hear,
    order_msg,
    position_msg,
)
from test_reconnect import held, reloads, socket
from vest_broker import Bracket, BrokerEvent, VestBroker

from vestpy.prices import Bar
from vestpy.session import now_ms
from vestpy.trade.feed import RECONNECT_S, TAB_BACK_S

D = Decimal
SIZE = D("0.0001")
AT_TRIGGER = book_msg("27219.5", "27220")  # a buy stop at 27220 fires on this ask
BROKERS: list[VestBroker] = []


@pytest.fixture(autouse=True)
def close_brokers() -> Iterator[None]:
    yield
    while BROKERS:
        BROKERS.pop().close(5)


def rigged(*, live: bool = True) -> tuple[Rig, VestBroker, list[str]]:
    said: list[str] = []
    broker = VestBroker(on_status=said.append, poll_s=0.02)
    BROKERS.append(broker)
    r = Rig(live=live, listener=broker.on_event)
    broker.start(r.trader)
    return r, broker, said


def until(check: Callable[[], bool], timeout_s: float = 3.0) -> bool:
    end = time.monotonic() + timeout_s
    while not check() and time.monotonic() < end:
        time.sleep(0.01)
    return check()


def drained(broker: VestBroker, count: int, timeout_s: float = 3.0) -> list[BrokerEvent]:
    """The next `count` events, or fewer if they don't come in time."""
    got: list[BrokerEvent] = []
    until(lambda: bool(got.extend(broker.drain())) or len(got) >= count, timeout_s)
    return got


def kinds(events: list[BrokerEvent]) -> list[str]:
    return [e.kind for e in events]


def market(**kw: Any) -> Bracket:
    return Bracket("long", SIZE, D("27100"), D("27400"), **kw)


def stop_entry() -> Bracket:
    return market(entry_type="stop", entry_price=D("27220"))


def exited(reason: str, price: str) -> dict[str, Any]:
    """Vest closing p1 on its stop loss or take profit."""
    close = order_msg(
        "filled", "FILLED", order_id="o2", side="sell", executed_quantity="0.0001", execution_price=price, fee="0.00007",
        position_order_type="POSITION_ORDER_TYPE_CLOSE", close_reason=reason,
    )
    return account_msg(
        8, [close], [position_msg("closed", close_price=price, close_reason=reason)],
        [exit_msg("COMPLETED"), exit_msg("CANCELED", "take_profit", "27400")],
    )


def filled_with(sl: str, tp: str) -> list[dict[str, Any]]:
    """Vest placing then filling o1, holding its stop and target at those levels."""

    def exits(event: str) -> list[dict[str, Any]]:
        return [exit_msg(event, trigger=sl), exit_msg(event, "take_profit", tp)]

    fill = order_msg("filled", "FILLED", executed_quantity="0.0001", execution_price="27220", fee="0.000069")
    return [
        account_msg(4, [order_msg("pending", "PLACED")], [position_msg("waiting", quantity="0")], exits("CREATED")),
        account_msg(6, [fill], [position_msg("opened")], exits("ACTIVATED")),
    ]


# Filled and stopped out in the one message, as when the stop is hit at once.
STOPPED_AT_ONCE = account_msg(
    6, [order_msg("filled", "FILLED", executed_quantity="0.0001", execution_price="27213.5", fee="0.000069")],
    [position_msg("closed", close_price="27099.5", close_reason="stop_loss")],
    [exit_msg("COMPLETED"), exit_msg("CANCELED", "take_profit", "27400")],
)


@pytest.mark.parametrize(("reason", "kind"), [("stop_loss", "stop_fill"), ("take_profit", "target_fill")])
def test_a_market_bracket_reports_its_fill_then_vests_exit(reason: str, kind: str) -> None:
    r, broker, said = rigged()
    r.form.on_submit = [PLACED, FILLED]
    bracket_id = broker.submit(market())
    fill, held = drained(broker, 2)
    assert (fill.kind, fill.bracket_id, fill.price, fill.size, fill.fee) == ("entry_fill", bracket_id, D("27213.5"), SIZE, D("0.000069"))
    assert (held.kind, held.stop_price, held.target_price) == ("protection_placed", D("27100"), D("27400"))
    r.form.say([exited(reason, "27099.5")])
    (out,) = drained(broker, 1)
    assert (out.kind, out.price, out.fee) == (kind, D("27099.5"), D("0.00007"))
    assert said == [] and r.submitted() == 1


def test_flatten_closes_the_brokers_own_position_by_its_id() -> None:
    r, broker, said = rigged()
    r.form.on_submit, r.form.on_close = [PLACED, FILLED], [CLOSED]
    broker.submit(market())
    assert kinds(drained(broker, 2)) == ["entry_fill", "protection_placed"]
    broker.flatten()
    (out,) = drained(broker, 1)
    assert (out.kind, out.price) == ("flatten_fill", D("27188"))
    assert r.form.did == ["fill", "submit buy", "close p1"] and said == []


def test_a_stop_entry_waits_in_vestpy_and_fills_at_its_trigger() -> None:
    r, broker, _ = rigged()
    r.form.on_submit = [PLACED, FILLED]
    broker.submit(stop_entry())
    assert drained(broker, 1, 0.3) == [] and r.form.did == ["fill"]
    hear(r.feed, AT_TRIGGER, "53.1")
    assert kinds(drained(broker, 2)) == ["entry_fill", "protection_placed"]
    assert r.form.did == ["fill", "submit buy"]


@pytest.mark.parametrize("bracket", [market(), stop_entry()])
def test_a_stop_hit_at_once_is_still_a_fill_and_then_a_stop_out(bracket: Bracket) -> None:
    r, broker, said = rigged()
    r.form.on_submit = [PLACED, STOPPED_AT_ONCE]
    broker.submit(bracket)
    if bracket.entry_type == "stop":
        assert until(lambda: r.trader.working is not None)
        hear(r.feed, AT_TRIGGER, "53.1")
    got = drained(broker, 3)
    assert kinds(got) == ["entry_fill", "protection_placed", "stop_fill"] and got[2].price == D("27099.5")
    assert said == []


def test_cancelling_a_waiting_entry_drops_it_and_sends_nothing() -> None:
    r, broker, _ = rigged()
    bracket_id = broker.submit(stop_entry())
    broker.cancel(bracket_id)
    (out,) = drained(broker, 1)
    assert (out.kind, out.reason) == ("cancelled", "cancelled by the bot")
    assert r.form.did == ["fill", "clear"] and r.trader.working is None


def test_a_dry_run_ends_cancelled_and_clicks_nothing() -> None:
    r, broker, said = rigged(live=False)
    broker.submit(market())
    (out,) = drained(broker, 1)
    assert (out.kind, out.reason) == ("cancelled", "dry run: nothing was sent")
    assert r.submitted() == 0 and said == []


def test_a_second_bracket_is_refused_while_one_is_open() -> None:
    r, broker, _ = rigged()
    r.form.on_submit = [PLACED, FILLED]
    first = broker.submit(market())
    drained(broker, 2)
    broker.submit(market())
    (out,) = drained(broker, 1)
    assert out.kind == "cancelled" and f"bracket {first} is still" in out.reason and r.submitted() == 1


def reconnected(r: Rig, *, listing: object) -> None:
    """The page loses its account socket, gets one back, and loads the open positions twice."""
    socket(r, PRIVATE, opened=False)
    socket(r, "9.1", opened=True)
    for _ in range(2):
        if r.feed.reconnecting:
            reloads(r, listing)
    assert until(lambda: not r.feed.reconnecting)


def test_a_position_closed_while_disconnected_is_an_exit_and_the_next_entry_may_go() -> None:
    r, broker, said = rigged()
    r.form.on_submit = [PLACED, FILLED]
    first = broker.submit(market())
    drained(broker, 2)
    reconnected(r, listing={"positions": None})
    (out,) = drained(broker, 1)
    assert (out.kind, out.bracket_id, out.price, out.fee) == ("flatten_fill", first, None, None)
    assert out.reason == "closed while the page was disconnected"
    assert until(lambda: len(said) == 1) and said[0].startswith(f"CRITICAL bracket {first}'s position closed")
    hear(r.feed, book_msg("27213", "27213.5"), "53.1")
    broker.submit(stop_entry())
    assert until(lambda: r.trader.working is not None) and broker.drain() == []


def test_a_position_still_open_after_a_reconnect_stays_the_brokers() -> None:
    r, broker, said = rigged()
    r.form.on_submit = [PLACED, FILLED]
    broker.submit(market())
    drained(broker, 2)
    reconnected(r, listing=held())
    assert drained(broker, 1, 0.2) == [] and said == []


def test_vestpys_refusal_arrives_as_cancelled_with_its_reason() -> None:
    r, broker, said = rigged()
    broker.submit(Bracket("long", D("0.01"), D("27100")))
    (out,) = drained(broker, 1)
    assert out.kind == "cancelled" and out.reason.startswith("refused: size 0.01 is over the limit")
    assert r.form.did == [] and said == []


def test_an_entry_vest_rejects_is_cancelled_and_the_next_one_may_go() -> None:
    r, broker, said = rigged()
    r.form.on_submit = [PLACED, NOT_FILLED]
    broker.submit(market())
    (out,) = drained(broker, 1)
    assert out.kind == "cancelled" and out.reason.startswith("Vest rejected it")
    assert said == [] and r.trader.halted is None


def test_a_send_with_no_clear_answer_is_unknown_and_blocks_every_later_entry() -> None:
    r, broker, said = rigged()  # the click gets no answer from Vest, so vestpy halts
    first = broker.submit(market())
    assert until(lambda: any(f"bracket {first}'s state is unknown" in line for line in said))
    assert broker.drain() == []
    broker.submit(market())
    (out,) = drained(broker, 1)
    assert out.kind == "cancelled" and f"bracket {first} is still" in out.reason
    assert r.submitted() == 1 and all(line.startswith("CRITICAL") for line in said)


def test_a_bracket_must_name_the_prices_its_entry_needs() -> None:
    with pytest.raises(ValueError, match="entry_price"):
        Bracket("long", SIZE, D("27100"), entry_type="stop")
    with pytest.raises(ValueError, match="entry_price"):
        Bracket("long", SIZE, D("27100"), entry_price=D("27220"))
    with pytest.raises(ValueError, match="entry_limit_price"):
        Bracket("long", SIZE, D("27100"), entry_type="stop_limit", entry_price=D("27220"))


# The bot


def bar(high: str, low: str, *, age_ms: int = 0) -> Bar:
    end = now_ms() - age_ms
    return Bar("NDX-USD-PERP", "1m", end - 60_000, end, D(low), D(high), D(low), D(high), D(1), "chart")


def test_the_bots_levels_are_put_on_the_tick() -> None:
    off_the_tick = bar("27219.625", "27210.125")
    assert levels(off_the_tick, D("0.25"), D("1.5")) == (D("27220"), D("27209.75"), D("27235.5"))


def test_the_bot_arms_a_bar_cancels_it_on_the_next_and_stops_after_its_trade() -> None:
    r, broker, said = rigged()
    r.form.on_submit = filled_with("27209.75", "27240.5")
    bot = BreakoutBot(broker, tick=D("0.25"), size=SIZE, rr=D(2), max_trades=1)
    bot.on_bar(bar("27219.75", "27210"))
    assert until(lambda: r.trader.working is not None) and r.form.did == ["fill"]
    bot.on_bar(bar("27219.75", "27210"))  # not triggered: cancelled, and nothing new armed on this bar
    assert until(lambda: r.trader.working is None) and r.form.did == ["fill", "clear"]
    assert until(lambda: bot.handle_events() or bot.active is None)
    bot.on_bar(bar("27219.75", "27210"))
    assert until(lambda: r.trader.working is not None)
    hear(r.feed, AT_TRIGGER, "53.1")
    assert until(lambda: r.submitted() == 1)
    r.form.say([exited("take_profit", "27240.5")])
    assert until(lambda: bot.handle_events() or bot.trades == 1)
    bot.on_bar(bar("27300", "27290"))
    assert drained(broker, 1, 0.2) == [] and r.submitted() == 1 and said == []


def test_the_bot_does_not_act_on_a_bar_that_came_late() -> None:
    r, broker, _ = rigged()
    bot = BreakoutBot(broker, tick=D("0.25"), size=SIZE, rr=D(2), max_trades=1)
    bot.on_bar(bar("27219.75", "27210", age_ms=60_000))
    assert bot.active is None and drained(broker, 1, 0.2) == [] and r.form.did == []


def test_the_bot_waits_out_a_lost_tab_and_ends_on_a_broken_feed() -> None:
    r = Rig(reattach=True)
    r.feed.ended("Inspector.detached")
    r.now += TAB_BACK_S + 1
    assert r.trader.health().codes == ("tab_gone",) and _broken(r.trader) is None
    r.feed.attached()
    r.now += RECONNECT_S + 1
    socket(r, "9.1", opened=False)
    assert "didn't get its account socket back" in (_broken(r.trader) or "")


def test_without_a_broker_the_bot_only_says_what_it_would_do(capsys: pytest.CaptureFixture[str]) -> None:
    bot = BreakoutBot(None, tick=D("0.25"), size=None, rr=D(2), max_trades=1)
    bot.on_bar(bar("27219.75", "27210"))
    assert "would arm a buy stop at 27220.00, stop 27209.75, target 27240.50" in capsys.readouterr().out
    assert bot.active is None

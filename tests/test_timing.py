from __future__ import annotations

import json
import threading
from decimal import Decimal
from typing import Any

import pytest
from rig import FILLED, PLACED, Rig, arm_stop, book_msg, hear

from vestpy.prices.events import Quote
from vestpy.trade import Refused
from vestpy.trade.events import CallTimed, Event, PageStep
from vestpy.trade.page_thread import SLOW_STEP_MS, PageThread

D = Decimal


def _timed(r: Rig) -> list[CallTimed]:
    return [e for e in r.events if isinstance(e, CallTimed)]


def _names(t: CallTimed) -> list[str]:
    return [name for name, _ in t.steps]


def test_the_page_thread_tells_every_job_and_only_slow_idle_steps() -> None:
    wall = [1_000_000]
    told: list[tuple[str, int | None, int, int]] = []
    thread = PageThread(every_s=60, wall_ms=lambda: wall[0])
    thread.on_step = lambda doing, queued, started, ended: told.append((doing, queued, started, ended))
    idle_ms = [0]
    idled = threading.Event()

    def idle() -> None:
        wall[0] += idle_ms[0]
        idled.set()

    thread.idle = idle
    thread.start()
    try:
        def job() -> None:
            wall[0] += 400

        thread.run(job, doing="a job")
        assert told[0] == ("a job", 1_000_000, 1_000_000, 1_000_400)
        idled.clear()
        idle_ms[0] = SLOW_STEP_MS
        thread.wake()
        assert idled.wait(2)
        idle_ms[0] = 0
        thread.run(lambda: None, doing="after")
    finally:
        thread.stop()
    assert [d for d, *_ in told] == ["a job", "idle", "after"]
    assert told[1][1] is None and told[1][3] - told[1][2] == SLOW_STEP_MS


def test_the_page_thread_counts_what_it_did_until_asked() -> None:
    wall = [0]
    thread = PageThread(every_s=60, wall_ms=lambda: wall[0])
    thread.start()
    try:
        def job() -> None:
            wall[0] += 30

        thread.run(job)
        stats = thread.take_stats()
        assert stats.jobs == 1 and stats.job_run_max_ms == 30 and stats.idle_steps >= 1
        assert thread.take_stats().jobs == 0
    finally:
        thread.stop()


def test_with_timing_a_market_entry_tells_its_steps_through_the_click() -> None:
    r = Rig(timing=True)
    r.form.on_submit = [PLACED, FILLED]
    r.buy()
    (t,) = _timed(r)
    assert t.call == "market" and t.outcome == "ok"
    assert t.queued_ms is not None and t.queued_ms <= t.started_ms <= t.ended_ms
    names = _names(t)
    for step in ("feed checked", "page path read", "page account read", "pop-up checked", "page counts read",
                 "page committed read", "account feed checked", "price and rules checked", "drawdown read",
                 "form filled", "form checked", "clicked", "order seen", "confirmed"):
        assert step in names
    assert [at for _, at in t.steps] == sorted(at for _, at in t.steps)
    assert "timing: market waited" in str(t)


def test_with_timing_a_refused_stop_entry_says_how_far_it_got() -> None:
    r = Rig(timing=True)
    with pytest.raises(Refused, match="already been reached"):
        r.trader.stop("buy", D("0.0001"), D("27200"), sl=D("27000"))
    (t,) = _timed(r)
    assert t.call == "stop" and t.outcome.startswith("Refused: the trigger 27200 has already been reached")
    assert _names(t)[-1] == "account feed checked"


def test_with_timing_a_stop_entry_firing_at_its_trigger_is_timed_too() -> None:
    r = Rig(timing=True)
    r.form.on_submit = [PLACED, FILLED]
    t = arm_stop(r)
    hear(r.feed, book_msg("27219.5", "27220"), "53.1")
    assert r.trader.wait_filled(t, 2) is not None
    fired = [x for x in _timed(r) if x.call.startswith("trigger")]
    assert len(fired) == 1 and fired[0].queued_ms is None and fired[0].outcome == "ok"
    assert _names(fired[0])[-1] == "confirmed"


def test_without_timing_nothing_is_timed() -> None:
    r = Rig()
    r.form.on_submit = [PLACED, FILLED]
    r.buy()
    assert not [e for e in r.events if isinstance(e, (CallTimed, PageStep))]


def _frame(r: Rig, chrome_s: float, bid: str, ask: str) -> None:
    payload = json.dumps(book_msg(bid, ask))
    r.feed.received({"method": "Network.webSocketFrameReceived",
                     "params": {"requestId": "53.1", "timestamp": chrome_s,
                                "response": {"opcode": 1, "payloadData": payload}}})


def _quotes(events: list[Event]) -> list[Quote]:
    return [e for e in events if isinstance(e, Quote)]


def test_a_quote_carries_when_chrome_received_it_once_chromes_clock_is_known() -> None:
    r = Rig(prices="ticks")
    _frame(r, 100.25, "27212", "27213")
    r.feed.received({"method": "Network.requestWillBeSent",
                     "params": {"requestId": "9", "timestamp": 100.0, "wallTime": 1_700_000_000.0}})
    _frame(r, 100.5, "27211", "27212")
    first, second = _quotes(r.events)[-2:]
    assert first.chrome_ms is None
    assert second.chrome_ms == 1_700_000_000_500


@pytest.mark.parametrize("bad", [None, "100", True])
def test_a_frame_without_a_usable_chrome_time_has_none(bad: Any) -> None:
    r = Rig(prices="ticks")
    r.feed.received({"method": "Network.requestWillBeSent",
                     "params": {"requestId": "9", "timestamp": 100.0, "wallTime": 1_700_000_000.0}})
    payload = json.dumps(book_msg("27210", "27211"))
    r.feed.received({"method": "Network.webSocketFrameReceived",
                     "params": {"requestId": "53.1", "timestamp": bad,
                                "response": {"opcode": 1, "payloadData": payload}}})
    assert _quotes(r.events)[-1].chrome_ms is None

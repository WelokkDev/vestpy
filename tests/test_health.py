"""`Trader.health()`, and the watch that tells when it changes, on the shared Rig."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from decimal import Decimal

import pytest
from rig import PLACED, PRIVATE, TAB, Rig, account_msg, arm_stop, book_msg, hear, resting_rig

from vestpy.markets import NQ
from vestpy.trade.events import Event, HealthChanged, Note
from vestpy.trade.feed import LiveFeed
from vestpy.trade.health import Health
from vestpy.trade.health_watch import HealthWatch

D = Decimal


def _fresh(r: Rig) -> None:
    """A bid/ask and an account message, both now."""
    hear(r.feed, book_msg(), "53.1")
    hear(r.feed, account_msg(2))


def _later_with_a_fresh_price(r: Rig) -> None:
    r.now += 46
    hear(r.feed, book_msg(), "53.1")


def _socket_closed(r: Rig) -> None:
    r.feed.received({"method": "Network.webSocketClosed", "params": {"requestId": PRIVATE}})


def _told(r: Rig) -> list[str]:
    return [str(e) for e in r.events if isinstance(e, HealthChanged)]


def _watch(r: Rig) -> HealthWatch:
    return HealthWatch(r.trader.health, r.emit, clock=lambda: r.now)


def test_health_is_ready_with_a_fresh_price_and_a_live_account_socket() -> None:
    r = Rig()
    h = r.trader.health()
    assert (h.state, h.reasons, h.why, h.working, str(h)) == ("ready", (), "", None, "ready")
    assert (h.book_age_s, h.account_quiet_s) == (0, 0)


HEALTH: list[tuple[Callable[[Rig], object], str, tuple[str, ...], str]] = [
    (lambda r: setattr(r, "now", r.now + 2.5), "waiting", ("book_stale",), "the bid/ask is 2.5 s old"),
    (_later_with_a_fresh_price, "waiting", ("account_quiet",), "the account socket has been silent for 46 s"),
    (lambda r: setattr(r, "now", r.now + 46), "waiting", ("account_quiet", "book_stale"),
     "the account socket has been silent for 46 s; the bid/ask is 46.0 s old"),
    (_socket_closed, "waiting", ("reconnecting",), "the page lost its account socket 0 s ago"),
    (lambda r: r.feed.received({"method": "Network.webSocketCreated", "params": {
        "requestId": "9.9", "url": "wss://ws.hz.vestmarkets.com/ws/private"}}), "waiting", ("reconnecting",),
     "checking the account against what Vest lists"),
    (lambda r: r.feed.ended("gone"), "broken", ("feed_broken",), "lost the tab (gone)"),
    (lambda r: hear(r.feed, {"channel": "account_state", "data": {}}), "broken", ("feed_broken",), "can't read"),
    (lambda r: setattr(r.trader, "halted", "something"), "broken", ("halted",), "halted: something"),
    (lambda r: r.trader.leave(), "broken", ("left",), "the trader has left"),
    (lambda r: r.page.stop(), "broken", ("page_stopped",), "the page's thread isn't running"),
]


@pytest.mark.parametrize(
    ("change", "state", "codes", "why"), HEALTH,
    ids=["old price", "quiet account", "both", "socket closed", "reconnected", "tab lost", "unreadable", "halted", "left",
         "page stopped"],
)
def test_health_says_who_has_to_act_and_why(
    change: Callable[[Rig], object], state: str, codes: tuple[str, ...], why: str
) -> None:
    r = Rig()
    change(r)
    h = r.trader.health()
    assert (h.state, h.codes) == (state, codes) and why in h.why


def test_a_feed_that_has_heard_nothing_waits_for_both_sockets() -> None:
    feed = LiveFeed(TAB, NQ, clock=lambda: 5.0)
    assert [(r.code, r.words) for r in feed.vitals().reasons()] == [
        ("no_account", "the account socket hasn't opened yet"), ("no_book", "no bid/ask yet")]
    assert feed.problem() == "the account socket hasn't opened yet"


def test_once_broken_an_old_price_is_beside_the_point() -> None:
    r = Rig()
    r.feed.ended("gone")
    r.now += 60
    h = r.trader.health()
    assert h.codes == ("feed_broken",) and (h.book_age_s, h.account_quiet_s) == (60, 60)


def test_health_names_a_stop_entry_waiting_for_its_trigger() -> None:
    r = Rig()
    t = arm_stop(r)
    assert r.trader.health().working is t and str(r.trader.health()) == f"ready; armed: {t}"
    r.now += 3  # an old price never triggers: this is what used to go unseen
    assert str(r.trader.health()) == f"waiting (the bid/ask is 3.0 s old); armed: {t}"


def test_health_names_a_limit_resting_on_vest() -> None:
    r = resting_rig()
    t = r.trader.limit("buy", D("0.0001"), D("27000"), sl=D("26900"))
    assert r.trader.health().working is t and str(r.trader.health()) == f"ready; resting: {t}"


def test_a_page_stuck_on_one_call_is_waiting_and_says_which(monkeypatch: pytest.MonkeyPatch) -> None:
    r = Rig()
    started, release = threading.Event(), threading.Event()

    def stuck() -> list[str]:
        started.set()
        release.wait(5)
        return []

    monkeypatch.setattr(r.form, "position_ids", stuck)
    flattening = threading.Thread(target=r.trader.flatten, daemon=True)
    flattening.start()
    try:
        assert started.wait(2)
        # Stuck means over twice the slowest normal call: six feed waits of the rig's 0.3 s.
        r.page_now += 3
        assert r.trader.health().state == "ready"
        r.page_now += 1
        h = r.trader.health()
        assert (h.state, h.codes, h.doing, h.busy_s) == ("waiting", ("page_busy",), "flatten", 4)
        assert h.why == "the page has been busy with flatten for 4 s"
    finally:
        release.set()
        flattening.join(2)
    assert r.form.until(lambda: r.trader.health().state == "ready")


def test_a_listener_can_ask_for_health_while_the_feed_hands_out_an_event() -> None:
    # The feed tells Vest's events while holding its lock. Health that took that lock, asked by
    # a listener on another thread, would wait for the feed, which waits for the listener.
    asked, answers = threading.Event(), list[Health]()

    def listener(event: Event) -> None:
        if isinstance(event, Note):
            asked.set()
            time.sleep(0.2)  # meanwhile an account message arrives, and the feed takes its lock
            answers.append(r.trader.health())

    r = Rig(listener=listener)
    told = threading.Thread(target=r.emit, args=(Note("told on another thread"),), daemon=True)
    heard = threading.Thread(target=lambda: asked.wait(2) and hear(r.feed, PLACED), daemon=True)
    told.start()
    heard.start()
    told.join(2)
    heard.join(2)
    assert not told.is_alive() and not heard.is_alive()
    assert [h.state for h in answers] == ["ready"]


def test_the_watch_keeps_short_waits_to_itself() -> None:
    r = Rig()
    watch = _watch(r)
    watch.check()
    for _ in range(3):  # the price sits still for a few seconds, again and again, as in a quiet market
        r.now += 3
        watch.check()
        r.now += 3
        watch.check()
        assert r.trader.health().codes == ("book_stale",)  # health() itself holds nothing back
        hear(r.feed, book_msg(), "53.1")
        watch.check()
    assert _told(r) == ["health: ready"]


def test_the_watch_tells_a_wait_once_it_lasts_and_its_end_at_once() -> None:
    r = Rig()
    watch = _watch(r)
    watch.check()
    watch.check()
    r.now += 3
    watch.check()
    r.now += 5  # every look for 5 s has seen it
    watch.check()
    r.now += 1  # older still, for the same reason
    watch.check()
    hear(r.feed, book_msg(), "53.1")
    watch.check()
    assert _told(r) == ["health: ready", "health: waiting (the bid/ask is 8.0 s old)", "health: ready"]


def test_the_first_look_is_told_as_it_is_and_then_held_as_usual() -> None:
    r = Rig()
    r.now += 3  # nothing has come for a while before the watch starts: prices only, in a quiet market
    watch = _watch(r)
    watch.check()
    r.now += 1
    watch.check()
    hear(r.feed, book_msg(), "53.1")
    watch.check()
    r.now += 3  # a new wait is held again
    watch.check()
    assert _told(r) == ["health: waiting (the bid/ask is 3.0 s old)", "health: ready"]


def test_each_waiting_reason_is_held_on_its_own() -> None:
    r = Rig()
    watch = _watch(r)
    watch.check()
    _later_with_a_fresh_price(r)  # the account socket silent for 46 s
    watch.check()
    r.now += 3  # and now the price sits still too
    watch.check()
    r.now += 2
    watch.check()
    assert r.trader.health().codes == ("account_quiet", "book_stale")
    r.now += 3
    watch.check()
    hear(r.feed, book_msg(), "53.1")
    watch.check()
    assert _told(r) == [
        "health: ready",
        "health: waiting (the account socket has been silent for 51 s)",
        "health: waiting (the account socket has been silent for 54 s; the bid/ask is 8.0 s old)",
        "health: waiting (the account socket has been silent for 54 s)",
    ]


def test_one_wait_giving_way_to_another_is_never_told_as_ready() -> None:
    r = Rig(reattach=True)
    watch = _watch(r)
    watch.check()
    r.feed.ended("Inspector.detached")
    watch.check()
    r.now += 6
    watch.check()
    r.feed.attached()  # found again: now its account is to be checked
    watch.check()
    watch.check()
    assert r.trader.health().codes[0] == "reconnecting"
    assert [t.split(" (")[0] for t in _told(r)] == ["health: ready", "health: waiting", "health: waiting"]
    assert "waiting for it to reconnect" in _told(r)[-1]


def test_broken_is_told_at_once_even_while_a_wait_is_held() -> None:
    r = Rig()
    watch = _watch(r)
    watch.check()
    r.now += 3
    watch.check()
    r.feed.ended("gone")
    watch.check()
    assert _told(r) == ["health: ready", "health: broken (lost the tab (gone))"]


def test_broken_stays_broken() -> None:
    r = Rig()
    watch = HealthWatch(r.trader.health, r.emit)
    watch.check()
    r.feed.ended("gone")
    watch.check()
    _fresh(r)  # messages still arrive, but nothing says none were missed
    watch.check()
    assert r.trader.health().state == "broken"
    assert _told(r) == ["health: ready", "health: broken (lost the tab (gone))"]


def test_the_watch_looks_by_itself_until_stopped() -> None:
    r = Rig()
    watch = HealthWatch(r.trader.health, r.emit, every_s=0.01)
    watch.start()
    try:
        assert r.form.until(lambda: len(_told(r)) == 1)
        r.feed.ended("gone")
        assert r.form.until(lambda: len(_told(r)) == 2)
    finally:
        watch.stop()
    assert _told(r) == ["health: ready", "health: broken (lost the tab (gone))"]


class _Fatal(BaseException):
    """Gets past the page thread's last-resort `except Exception`: one way it could die."""


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_page_thread_that_dies_is_broken_and_its_armed_entry_shows() -> None:
    r = Rig()
    t = arm_stop(r)

    def die() -> None:
        raise _Fatal("gone")

    r.page.idle = die
    r.page.wake()
    assert r.form.until(lambda: not r.page.running())
    # Nothing watches the trigger now: before, this read "ready; armed: ..."
    assert str(r.trader.health()) == f"broken (the page's thread isn't running); armed: {t}"
    with pytest.raises(RuntimeError, match="isn't running"):
        r.buy()

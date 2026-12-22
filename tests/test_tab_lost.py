from __future__ import annotations

import threading
import time
from decimal import Decimal

import pytest
from rig import FILLED, PLACED, Rig, arm_stop

from vestpy.trade import Halted, Refused
from vestpy.trade.connect import bounded
from vestpy.trade.events import Disarmed


def _holding() -> Rig:
    r = Rig()
    r.form.on_submit = [PLACED, FILLED]
    r.buy()
    return r


def _listed(monkeypatch: pytest.MonkeyPatch, listed: bool) -> None:
    def ask(_target: object) -> bool:
        return listed

    monkeypatch.setattr("vestpy.trade.feed.still_listed", ask)


@pytest.mark.parametrize("act", ["flatten", "close", "cancel"])
def test_nothing_touches_a_page_whose_tab_is_gone(act: str) -> None:
    r = _holding()
    r.feed.ended("Inspector.detached")
    r.form.did.clear()
    calls = {
        "flatten": r.trader.flatten,
        "close": lambda: r.trader.close("any"),
        "cancel": lambda: r.trader.cancel("any"),
    }
    started = time.monotonic()
    with pytest.raises(Refused, match="the tab is gone"):
        calls[act]()
    assert time.monotonic() - started < 1 and r.form.did == []


@pytest.mark.parametrize("why", ["Inspector.detached", "Inspector.targetCrashed"])
def test_a_detached_or_crashed_tab_is_lost_without_asking_chrome(
    monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    def never(_target: object) -> bool:
        raise AssertionError("asked Chrome")

    monkeypatch.setattr("vestpy.trade.feed.still_listed", never)
    r = Rig()
    r.feed.ended(why)
    assert r.feed.tab_lost


def test_a_dropped_reader_with_its_tab_still_open_still_closes_the_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _listed(monkeypatch, True)
    r = _holding()
    r.form.ids = ["p1"]  # the page shows the position
    r.feed.ended("ConnectionResetError: the socket dropped")
    assert not r.feed.tab_lost
    r.form.did.clear()
    with pytest.raises(Halted):  # clicked, but a broken feed can't confirm it
        r.trader.flatten()
    assert "close p1" in r.form.did


def test_a_dropped_reader_whose_tab_is_gone_counts_as_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    _listed(monkeypatch, False)
    r = Rig()
    r.feed.ended("ConnectionResetError: the socket dropped")
    assert r.feed.tab_lost


@pytest.mark.parametrize("why", ["stopped", "the tab left Vest"])
def test_stopping_or_leaving_vest_is_not_a_lost_tab(monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    _listed(monkeypatch, False)
    r = Rig()
    r.feed.ended(why)
    assert not r.feed.tab_lost


def test_a_waiting_stop_entry_lost_with_its_tab_is_dropped_without_touching_the_form() -> None:
    r = Rig()
    arm_stop(r)
    stuck = threading.Event()

    def hang() -> None:
        stuck.wait(30)

    r.form.clear = hang
    r.feed.ended("Inspector.detached")
    r.page.wake()
    assert r.form.until(lambda: any(isinstance(e, Disarmed) for e in r.events))
    started = time.monotonic()
    with pytest.raises(Refused, match="the tab is gone"):
        r.trader.flatten()
    assert time.monotonic() - started < 1
    stuck.set()


def test_a_refusal_never_waits_behind_a_stuck_page_call() -> None:
    r = Rig()
    stuck = threading.Event()
    threading.Thread(target=lambda: r.page.run(lambda: stuck.wait(30)), daemon=True).start()
    assert r.form.until(lambda: r.page.busy() is not None)
    r.feed.ended("Inspector.detached")
    started = time.monotonic()
    with pytest.raises(Refused, match="the tab is gone"):
        r.trader.flatten()
    assert time.monotonic() - started < 1
    stuck.set()


def test_a_new_entry_is_refused_once_the_tab_is_gone() -> None:
    r = Rig()
    r.feed.ended("Inspector.detached")
    with pytest.raises(Refused, match="the tab is gone"):
        r.trader.market("buy", Decimal("0.0001"), sl=Decimal("27100"))


def test_a_bounded_step_reports_failure_or_being_stuck_and_never_waits_longer() -> None:
    def boom() -> None:
        raise ValueError("no page")

    assert bounded(lambda: None, 1) is None
    assert bounded(boom, 1) == "ValueError: no page"
    never = threading.Event()
    started = time.monotonic()
    assert bounded(never.wait, 0.2) == "still busy after 0.2 s"
    assert time.monotonic() - started < 1

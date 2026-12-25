"""Losing the tab and finding it again: the trader waits, moves to the market's tab once it shows
the account, and checks the account there before it acts on anything."""

from __future__ import annotations

import copy
import queue
import threading
import time
from dataclasses import replace

import pytest
from rig import (
    FILLED,
    LIMIT_PLACED,
    LIMIT_RESTS,
    NQ,
    PLACED,
    PRIVATE,
    TAB,
    D,
    Rig,
    account_msg,
    arm_stop,
    book_msg,
    hear,
    position_msg,
)
from test_reconnect import FLAT, held, reloads, socket, told, until

from vestpy.cdp import Target
from vestpy.downloads import Downloads
from vestpy.trade import Entry, Halted, Passed, Refused
from vestpy.trade.events import Disarmed, Note, PositionClosed, StillArmed
from vestpy.trade.feed import RECONNECT_S, TAB_BACK_S, LiveFeed
from vestpy.trade.form import FormError
from vestpy.trade.resync import GONE
from vestpy.trade.tab_finder import LOOK_EVERY_S, OPEN_AFTER_S, SETTLE_S, TabFinder

REOPENED = replace(TAB, id="tab2", ws_url="ws://127.0.0.1:9222/y")


class Link:
    dead = False  # as with a crashed tab, which Chrome still lists

    def page(self, url: str) -> str:
        if self.dead:
            raise Refused("expected one page on that tab, found 0")
        return url


class Desk:
    """A rig whose trader has a tab finder, and the tabs Chrome lists, set by hand."""

    def __init__(self, r: Rig) -> None:
        self.r = r
        self.tabs: list[Target] | None = []  # None: Chrome isn't running
        self.opened: list[str] = []
        self.reloaded: list[str] = []
        self.link = Link()
        self.finder = TabFinder(
            r.feed, r.form, self.link, r.emit, port=9222, market="NAS100-PERP", account="Account 02 Instant",  # type: ignore[arg-type]
            tabs=self.listed, open_page=lambda url, _port: self.opened.append(url),
            reload=lambda t: self.reloaded.append(t.id), clock=lambda: r.now,
        )

    def listed(self, _port: int) -> list[Target]:
        if self.tabs is None:
            raise ConnectionRefusedError("no Chrome")
        return self.tabs

    def look(self, after_s: float = LOOK_EVERY_S) -> None:
        self.r.now += after_s
        self.r.page.run(self.finder.keep)

    def taken(self) -> None:
        """The tab is open, taken, attached to and refreshed, and its account socket is open."""
        self.tabs = [REOPENED]
        for _ in range(5):
            self.look()
            if self.r.feed._offered:  # pyright: ignore[reportPrivateUsage]
                break
        assert not self.r.feed.wants_tab
        self.r.feed.attached()
        socket(self.r, "9.1", opened=True)

    def back(self, positions: object = FLAT, *, times: int = 1, bid: str = "27212.5", ask: str = "27213.5") -> None:
        """The tab is open again: it is taken and attached to, refreshed, and the account comes back."""
        self.taken()
        for _ in range(times):
            reloads(self.r, positions)
        until(lambda: not self.r.feed.reconnecting)
        hear(self.r.feed, book_msg(bid, ask), "53.9")


def lost(why: str = "Inspector.detached", *, holding: bool = False) -> Desk:
    r = Rig(reattach=True)
    if holding:
        r.form.on_submit = [PLACED, FILLED]
        r.buy()
    r.feed.ended(why)
    return Desk(r)


def notes(r: Rig) -> list[str]:
    return [e.text for e in r.events if isinstance(e, Note)]


@pytest.mark.parametrize("why", ["Inspector.detached", "Inspector.targetCrashed", "the tab left Vest", "ConnectionResetError: dropped"])
def test_a_lost_tab_is_waited_for_and_the_same_trader_trades_on_the_reopened_one(why: str) -> None:
    d = lost(why)
    r = d.r
    assert r.feed.broken is None and r.trader.health().codes == ("tab_lost",)
    with pytest.raises(Refused, match="the tab is gone.*once vestpy has the tab back"):
        r.buy()
    d.back()
    assert r.trader.health().state == "ready" and len(told(r)) == 1
    r.form.on_submit = [PLACED, FILLED]
    assert r.buy().position.open


def test_a_position_still_open_when_the_tab_is_back_can_be_closed_there() -> None:
    d = lost(holding=True)
    d.back(held())
    assert [p.position_id for p in d.r.feed.state.open_positions()] == ["p1"]
    assert "Vest lists the account as vestpy had it" in told(d.r)[0]


def test_a_position_that_closed_while_the_tab_was_gone_is_told_closed() -> None:
    d = lost(holding=True)
    d.back(FLAT, times=2)  # one look isn't believed, as after any reconnect
    assert d.r.feed.state.positions["p1"].close_reason == GONE
    assert "closed while disconnected: p1" in told(d.r)[0]


def test_a_position_missing_from_the_new_tabs_first_look_only_is_still_open() -> None:
    d = lost(holding=True)
    d.taken()
    reloads(d.r, FLAT)
    until(lambda: not d.r.feed.new_tab)  # the page is the right account's
    assert d.r.feed.reconnecting and told(d.r) == []
    reloads(d.r, held())
    assert not d.r.feed.reconnecting and d.r.feed.state.positions["p1"].open


def test_even_an_unchanged_account_waits_for_the_new_page_to_show_whose_it_is() -> None:
    d = lost()
    d.tabs = [REOPENED]
    d.look()
    d.r.feed.attached()
    d.r.form.loaded = False  # refreshing: it can look flat, or like another account
    socket(d.r, "9.1", opened=True)
    reloads(d.r, FLAT)
    time.sleep(0.2)
    assert d.r.feed.reconnecting and told(d.r) == []
    d.r.form.loaded = True
    until(lambda: not d.r.feed.reconnecting)
    assert len(told(d.r)) == 1


def let_go(r: Rig) -> None:
    """The trader has let the tab go: the reader ends, as its own thread would."""
    until(lambda: r.feed._letting_go is not None)  # pyright: ignore[reportPrivateUsage]
    why = r.feed._letting_go  # pyright: ignore[reportPrivateUsage]
    assert why is not None
    r.feed.ended(why)


def test_a_refresh_that_lands_on_another_account_is_waited_out_and_nothing_of_it_is_believed() -> None:
    d = lost(holding=True)
    r = d.r
    before = copy.deepcopy(r.feed.state)
    d.taken()
    r.form.shown = "01 Account 01 Silver"  # as the page can after a refresh
    theirs = account_msg(9, [], [position_msg("opened", position_id="p9", account_id="other")], account_id="other")
    hear(r.feed, theirs, "9.1")
    reloads(r, FLAT)  # that account is flat: by itself that reads as p1 closed
    let_go(r)
    assert r.feed.broken is None and r.trader.halted is None and told(r) == []
    assert r.feed.state == before and "'01 Account 01 Silver', not 'Account 02 Instant'" in r.trader.health().why
    r.form.shown = "02 Account 02 Instant"
    d.back(held())
    assert r.trader.health().state == "ready" and r.feed.state.positions["p1"].open


def test_an_account_heard_for_the_first_time_on_an_unconfirmed_page_isnt_kept() -> None:
    d = lost()
    assert d.r.feed.state.account_id is None
    d.taken()
    d.r.form.shown = "01 Account 01 Silver"
    hear(d.r.feed, account_msg(9, account_id="other"), "9.1")
    reloads(d.r, FLAT)
    let_go(d.r)
    assert d.r.feed.state.account_id is None


def test_a_page_that_switches_account_in_an_ordinary_reconnect_is_waited_out_too() -> None:
    r = Rig(reattach=True)
    r.form.on_submit = [PLACED, FILLED]
    r.buy()
    r.form.shown = "01 Account 01 Silver"
    socket(r, PRIVATE, opened=False)
    socket(r, "9.1", opened=True)
    reloads(r, FLAT)
    reloads(r, FLAT)
    let_go(r)
    assert r.feed.broken is None and r.feed.tab_lost and r.feed.state.positions["p1"].open


def test_a_tab_just_switched_to_the_right_account_is_given_a_moment_before_its_refresh() -> None:
    d = lost()
    d.tabs, d.r.form.shown = [REOPENED], "01 Account 01 Silver"
    d.look()
    d.r.form.shown = "02 Account 02 Instant"
    d.look(1)
    assert d.r.feed.wants_tab
    d.look(SETTLE_S)
    assert not d.r.feed.wants_tab


def test_an_armed_stop_waits_out_the_loss_and_is_filled_in_again_on_the_new_page() -> None:
    r = Rig(reattach=True)
    t = arm_stop(r)
    r.feed.ended("Inspector.detached")
    time.sleep(0.2)
    assert r.trader.working == t and not [e for e in r.events if isinstance(e, Disarmed)]
    assert r.form.fields is not None
    r.form.fields = replace(r.form.fields, size=None)  # a new page starts empty
    Desk(r).back()
    until(lambda: any(isinstance(e, StillArmed) for e in r.events))
    assert r.form.fields.size == t.entry.size and r.trader.working is not None
    r.form.on_submit = [PLACED, FILLED]
    hear(r.feed, book_msg("27219.5", "27220"), "53.9")
    got = r.trader.wait_filled(t, 2)
    assert got is not None and got.order is not None and r.submitted() == 1


def test_a_stop_whose_trigger_was_passed_while_the_tab_was_gone_is_never_sent_late() -> None:
    r = Rig(reattach=True)
    t = arm_stop(r)
    r.feed.ended("Inspector.detached")
    Desk(r).back(bid="27229.5", ask="27230")
    with pytest.raises(Passed):
        r.trader.wait_filled(t, 2)
    assert r.submitted() == 0


def test_a_price_from_before_the_loss_never_judges_the_armed_stop() -> None:
    r = Rig(reattach=True)
    arm_stop(r)
    r.feed.ended("Inspector.detached")
    r.feed.attached()  # all within the two seconds a price counts as fresh
    socket(r, "9.1", opened=True)
    reloads(r, FLAT)
    until(lambda: not r.feed.reconnecting)
    time.sleep(0.2)
    assert r.trader.health().codes == ("no_book",) and not [e for e in r.events if isinstance(e, StillArmed)]


def test_flattening_while_the_tab_is_gone_drops_an_armed_stop_for_good() -> None:
    r = Rig(reattach=True)
    t = arm_stop(r)
    r.feed.ended("Inspector.detached")
    with pytest.raises(Refused, match="the tab is gone"):
        r.trader.flatten()
    with pytest.raises(Refused, match="flattening"):
        r.trader.wait_filled(t, 1)
    r.form.on_submit = [PLACED, FILLED]
    Desk(r).back(bid="27219.5", ask="27220")
    time.sleep(0.2)
    assert r.trader.working is None and r.submitted() == 0


def test_flattening_while_the_page_reconnects_drops_an_armed_stop_too() -> None:
    r = Rig(reattach=True)
    arm_stop(r)
    socket(r, PRIVATE, opened=False)
    with pytest.raises(Refused, match="reconnecting"):
        r.trader.flatten()
    assert r.trader.working is None


def test_an_armed_stop_stays_armed_when_the_price_goes_quiet_while_its_form_is_filled_again() -> None:
    r = Rig(reattach=True)
    t = arm_stop(r)
    r.feed.ended("Inspector.detached")
    assert r.form.fields is not None
    r.form.fields = replace(r.form.fields, size=None)
    fill = r.form.fill

    def slow(entry: Entry, unit: str) -> None:
        fill(entry, unit)
        r.now += 2.5  # with no new bid/ask

    r.form.fill = slow
    Desk(r).back()
    until(lambda: r.form.did.count("fill") == 2)
    time.sleep(0.1)
    assert r.trader.working == t and not [e for e in r.events if isinstance(e, (Disarmed, StillArmed))]
    hear(r.feed, book_msg("27212.5", "27213.75"), "53.9")
    until(lambda: any(isinstance(e, StillArmed) for e in r.events))
    assert r.form.did.count("fill") == 2  # it was filled in already


def test_an_armed_stop_outlasts_a_tab_lost_again_while_its_form_is_filled_again() -> None:
    r = Rig(reattach=True)
    t = arm_stop(r)
    r.feed.ended("Inspector.detached")
    assert r.form.fields is not None
    r.form.fields = replace(r.form.fields, size=None)
    fill = r.form.fill

    def goes(entry: Entry, unit: str) -> None:
        threading.Timer(0.1, r.feed.ended, ("Inspector.detached",)).start()  # the feed hears of it later
        raise FormError("typing into size-input: Target page, context or browser has been closed")

    r.form.fill = goes
    d = Desk(r)
    d.back()
    until(lambda: r.feed.tab_lost)
    r.form.fill = fill
    time.sleep(0.1)
    assert r.trader.working == t
    d.back()
    until(lambda: any(isinstance(e, StillArmed) for e in r.events))
    assert not [e for e in r.events if isinstance(e, Disarmed)]


def test_a_form_that_cant_be_filled_again_still_drops_the_stop() -> None:
    r = Rig(reattach=True)
    t = arm_stop(r)
    r.feed.ended("Inspector.detached")
    r.form.dialog = True  # a pop-up on the new page
    assert r.form.fields is not None
    r.form.fields = replace(r.form.fields, size=None)
    Desk(r).back()
    with pytest.raises(Refused, match="couldn't be filled again.*pop-up"):
        r.trader.wait_filled(t, 3)


def test_leaving_with_the_form_filled_in_and_no_link_to_the_page_says_so() -> None:
    r = Rig(reattach=True)
    arm_stop(r)
    r.feed.ended("ConnectionResetError: dropped")  # the tab itself may be fine
    r.form.did.clear()
    r.trader.leave()
    assert r.form.did == [] and sum("the order form wasn't cleared" in n for n in notes(r)) == 1


def test_an_unconfirmed_page_tells_nothing_of_an_account_not_heard_before() -> None:
    d = lost()
    d.taken()
    hear(d.r.feed, account_msg(9, [], [position_msg("closed", position_id="p9", account_id="other")], account_id="other"), "9.1")
    assert d.r.feed.state.account_id is None and not [e for e in d.r.events if isinstance(e, PositionClosed)]


def test_a_close_heard_on_a_new_tab_that_goes_again_is_told_once() -> None:
    d = lost(holding=True)
    r = d.r
    d.taken()
    r.form.loaded = False  # not confirmed yet
    hear(r.feed, account_msg(9, [], [position_msg("closed")]), "9.1")
    r.feed.ended("Inspector.detached")
    assert r.feed.state.positions["p1"].closed
    r.form.loaded = True
    d.back(FLAT)
    assert sum(isinstance(e, PositionClosed) for e in r.events) == 1
    assert "Vest lists the account as vestpy had it" in told(r)[0]


def test_a_resting_limit_still_halts_since_its_fill_would_go_unseen() -> None:
    r = Rig(reattach=True)
    r.form.on_submit = [LIMIT_PLACED, LIMIT_RESTS]
    t = r.trader.limit("buy", D("0.0001"), D("27000"), sl=D("26900"))
    r.feed.ended("Inspector.detached")
    with pytest.raises(Halted, match="a limit order is out there"):
        r.trader.wait_filled(t, 2)


def test_a_tab_nobody_reopens_is_opened_once_and_health_asks_for_a_person_after_a_minute() -> None:
    d = lost()
    d.look()
    assert d.opened == []  # a person gets the first go
    d.look(OPEN_AFTER_S)
    d.look(OPEN_AFTER_S)
    assert d.opened == ["https://next.vestmarkets.com/trade/NAS100-PERP"]
    d.r.now += TAB_BACK_S
    h = d.r.trader.health()
    assert (h.state, h.codes) == ("broken", ("tab_gone",)) and "carries on once" in h.why
    d.r.now += 10 * RECONNECT_S
    d.back()  # however long it took
    assert d.r.trader.health().state == "ready"


def test_a_chrome_that_comes_back_gives_a_person_the_first_go_again() -> None:
    d = lost()
    d.tabs = None
    d.look(3 * OPEN_AFTER_S)
    d.tabs = []  # running again, and its restored tabs aren't listed yet
    d.look()
    d.look(OPEN_AFTER_S - 1)
    assert d.opened == []
    d.look(1)
    assert len(d.opened) == 1


def test_a_tab_that_couldnt_be_opened_is_tried_again_after_as_long() -> None:
    d = lost()
    tries: list[float] = []

    def busy(_url: str, _port: int) -> None:
        tries.append(d.r.now)
        if len(tries) == 1:
            raise TimeoutError("timed out")

    d.finder._open_page = busy  # pyright: ignore[reportPrivateUsage]
    for _ in range(40):
        d.look()
    assert len(tries) == 2 and tries[1] - tries[0] == OPEN_AFTER_S


def test_a_tab_that_doesnt_answer_is_reloaded_and_not_opened_twice() -> None:
    d = lost("Inspector.targetCrashed")
    d.tabs, d.link.dead = [REOPENED], True
    d.look()
    assert "reload it if it has crashed" in d.r.trader.health().why
    d.look(OPEN_AFTER_S - 1)
    assert d.reloaded == []
    d.look(1)
    assert d.reloaded == ["tab2"] and d.opened == []
    d.link.dead = False
    d.back()
    assert d.r.trader.health().state == "ready"


def test_a_page_that_dies_while_it_waits_for_a_login_is_linked_again() -> None:
    d = lost()
    d.tabs, d.r.form.loaded = [REOPENED], False
    d.look()
    d.look()
    assert sum(x.startswith("use ") for x in d.r.form.did) == 1
    wait_loaded = d.r.form.wait_loaded

    def crashed(timeout_ms: int = 0) -> None:
        raise RuntimeError("Locator.count: Target crashed")

    d.r.form.wait_loaded = crashed
    d.look()
    d.r.form.wait_loaded, d.r.form.loaded = wait_loaded, True  # reloaded by hand, under the same id
    d.back()
    assert sum(x.startswith("use ") for x in d.r.form.did) == 2


@pytest.mark.parametrize(
    ("tabs", "shown", "loaded", "why"),
    [
        (None, "02 Account 02 Instant", True, "is Vest Chrome open?"),
        ([REOPENED, TAB], "02 Account 02 Instant", True, "2 tabs are on NAS100-PERP: close all but one"),
        ([REOPENED], "02 Account 02 Instant", False, "is it logged in?"),
        ([REOPENED], "01 Account 01 Silver", True, "the page shows '01 Account 01 Silver', not 'Account 02 Instant'"),
    ],
    ids=["no Chrome", "two tabs", "logged out", "another account"],
)
def test_a_tab_it_cant_use_is_left_alone_and_said_once(tabs: list[Target] | None, shown: str, loaded: bool, why: str) -> None:
    d = lost()
    d.tabs, d.r.form.shown, d.r.form.loaded = tabs, shown, loaded
    for _ in range(3):
        d.look()
    assert sum(why in n for n in notes(d.r)) == 1 and why in d.r.trader.health().why
    assert d.r.feed.tab_lost and d.r.feed.broken is None and d.opened == []
    assert sum(x.startswith("use ") for x in d.r.form.did) <= 1  # waiting for a login doesn't link again
    d.r.form.shown, d.r.form.loaded = "02 Account 02 Instant", True
    d.back()
    assert d.r.trader.health().state == "ready"


def test_a_call_waiting_on_vest_stops_waiting_when_the_tab_goes() -> None:
    r = Rig(reattach=True)
    started = time.monotonic()
    threading.Timer(0.1, r.feed.ended, ("Inspector.detached",)).start()
    assert r.feed.wait_for(lambda: None, 10) is None and time.monotonic() - started < 2


def test_a_new_tab_gets_the_full_reconnect_limit_however_long_the_old_one_was_gone() -> None:
    d = lost()
    d.r.now += 2 * RECONNECT_S
    d.r.feed.attached()
    socket(d.r, "9.1", opened=True)
    assert d.r.feed.broken is None and d.r.feed.reconnecting
    d.r.now += RECONNECT_S + 1
    socket(d.r, "9.1", opened=False)
    assert d.r.feed.broken is not None and "didn't get its account socket back" in d.r.feed.broken


class Session:
    """One link to Chrome: `say` queues what the tab sends."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.said: queue.Queue[dict[str, object]] = queue.Queue()

    def send(self, method: str, params: dict[str, object] | None = None) -> int:
        self.sent.append(method)
        return len(self.sent)

    def recv(self) -> dict[str, object] | None:
        try:
            return self.said.get(timeout=0.02)
        except queue.Empty:
            return None

    def close(self) -> None: ...


def test_the_feeds_own_thread_moves_to_the_new_tab_refreshes_it_and_survives_a_failed_try() -> None:
    first, second = Session(), Session()
    links: dict[str, Session] = {TAB.ws_url: first, REOPENED.ws_url: second}
    tries: list[str] = []

    def connect(url: str) -> Session:
        tries.append(url)
        if len(tries) == 2:
            raise ConnectionRefusedError("not yet")
        return links[url]

    feed = LiveFeed(TAB, NQ, connect=connect, reattach=True)
    feed.start()
    until(lambda: "Page.reload" in first.sent)
    first.said.put({"method": "Inspector.detached"})
    until(lambda: feed.wants_tab)
    feed.attach(REOPENED)
    assert not feed.wants_tab  # one is on its way
    until(lambda: feed.wants_tab)  # that try failed
    assert "not yet" in feed.vitals().lost_why
    feed.attach(REOPENED)
    until(lambda: not feed.tab_lost)
    assert second.sent == ["Page.enable", "Network.enable", "Page.reload"] and feed.target == REOPENED
    feed.stop()
    feed.join(5)
    assert not feed.is_alive() and tries == [TAB.ws_url, REOPENED.ws_url, REOPENED.ws_url]


def test_a_tab_let_go_is_lost_and_can_be_attached_to_again() -> None:
    sessions = [Session(), Session()]
    links = iter(sessions)
    feed = LiveFeed(TAB, NQ, connect=lambda _url: next(links), reattach=True)
    feed.start()
    until(lambda: "Page.reload" in sessions[0].sent)
    feed.let_go("the page shows another account")
    until(lambda: feed.wants_tab)
    assert feed.vitals().lost_why == "the page shows another account"
    feed.attach(TAB)
    until(lambda: not feed.tab_lost)
    time.sleep(0.1)
    assert not feed.tab_lost and feed.is_alive()  # let go once, not again
    feed.stop()
    feed.join(5)


def test_an_answer_on_the_new_link_is_never_taken_for_one_the_old_link_owed() -> None:
    got: list[object] = []
    downloads = Downloads(lambda _url: True, lambda body, failed, _tag: got.append((body, failed)))
    old = Session()
    downloads.received({"method": "Network.requestWillBeSent", "params": {"requestId": "r", "request": {"url": "u"}}}, old)
    downloads.received({"method": "Network.loadingFinished", "params": {"requestId": "r"}}, old)
    assert old.sent == ["Network.getResponseBody"]
    downloads.forget()
    downloads.received({"id": 1, "result": {}}, Session())  # commands are numbered from 1 again
    assert got == []


def test_a_feed_with_no_tab_still_stops() -> None:
    session = Session()
    session.said.put({"method": "Inspector.detached"})
    feed = LiveFeed(TAB, NQ, connect=lambda _url: session, reattach=True)
    feed.start()
    until(lambda: feed.wants_tab)
    feed.stop()
    feed.join(5)
    assert not feed.is_alive()

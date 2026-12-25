"""One Vest tab's live account state and best bid/ask, read through Chrome's debugging port.

Sends nothing to Vest, apart from refreshing the tab once at the start: that is how
we see the private socket open, so we can tell later if it goes. When the page loses it,
the feed waits while the page reconnects (`reconnecting`), then checks the account against
what Vest lists once the page reloads it (`vestpy.trade.resync`). Messages sent meanwhile
are lost, and Vest doesn't send them again. Anything that can't be trusted afterwards (no
socket back within RECONNECT_S, an account that doesn't match, a message that doesn't parse)
sets `broken`, and it stays set.

With `reattach`, losing the tab (closed, crashed, off Vest, or this link to Chrome dropped)
isn't the end: the feed keeps what it knew and waits, for as long as it takes, for `attach` to
hand it the market's tab again (`vestpy.trade.tab_finder`). It refreshes that tab and checks the
account as after any reconnect. Without `reattach` a lost tab breaks it.

With `account=False` it watches prices only, and refreshes only with `reload`.

Each change Vest reports goes to `emit` as an event, on this feed's thread, before
anyone can read the change, so nothing acts on it before the listener hears it.
`on_change` is called after every update, so the trader can look again.

It follows which channels the page has on (`vestpy.channels`): `book_off` says the page
dropped the bid/ask, as it does when it leaves the trade page. A price stream, if given,
hears this market's other channels; its troubles never break the feed.

`vitals()` says how the feed is doing without taking its lock, so `Trader.health()`
can answer from any thread, even while the feed holds the lock to hand out an event.
"""

from __future__ import annotations

import json
import math
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

from vestpy.cdp import (
    DETACHED,
    LEFT_VEST,
    STOPPED,
    CdpSession,
    TabReader,
    Target,
    child,
    connect_session,
    params,
    received_text,
    sent_text,
    still_listed,
)
from vestpy.channels import Channels
from vestpy.downloads import Downloads
from vestpy.fields import UnexpectedShape
from vestpy.markets import Market
from vestpy.messages import TopOfBook, parse_depth
from vestpy.trade.account import CHANNEL, AccountState, parse_account
from vestpy.trade.events import Event, Note, Resynced, reported
from vestpy.trade.health import Code, Reason
from vestpy.trade.resync import (
    POSITIONS,
    RESTING,
    Listed,
    Verdict,
    check,
    listed_positions,
    resting_orders,
    settle,
)

if TYPE_CHECKING:
    from vestpy.prices.stream import PriceStream

PRIVATE_PATH = "/ws/private"
# CDP events that carry both Chrome's monotonic `timestamp` and the wall clock (`wallTime`), in seconds
CHROME_CLOCK = frozenset({"Network.requestWillBeSent", "Network.webSocketWillSendHandshakeRequest"})
QUIET_AFTER_S = 45.0  # the page pings the private socket every 30 s
BOOK_MAX_AGE_S = 2.0
RECONNECT_S = 300.0  # the page can take about a minute to reconnect once the network is back
TAB_BACK_S = 60.0  # a tab gone for longer needs a person, though it is still looked for
ACCOUNT: frozenset[Code] = frozenset(
    {"tab_lost", "tab_gone", "feed_broken", "no_account", "account_quiet", "reconnecting"}
)


@dataclass(frozen=True, slots=True)
class LostTab:
    at: float  # the feed's clock
    why: str
    trouble: str | None = None  # why it can't be attached to again yet


@dataclass(frozen=True, slots=True)
class Vitals:
    """How the feed is doing. The ages are None until there is something to measure."""

    broken: str | None
    book_age_s: float | None  # since the last bid/ask
    account_quiet_s: float | None  # since the account socket last spoke (or opened)
    book_off: bool = False  # the page unsubscribed the bid/ask
    account: bool = True
    down_s: float | None = None  # since the page lost its account socket; None while it has one
    checking: bool = False  # the page has a socket back, and the account is being checked
    prices: tuple[Reason, ...] = ()  # the price stream's; never in `reasons()`
    lost_s: float | None = None  # since the tab was lost; None while there is one
    lost_why: str = ""

    def reasons(self) -> list[Reason]:
        """Why the feed can't be trusted right now, worst first; empty when it can."""
        found: list[Reason] = []
        if self.broken is not None:
            found.append(Reason("feed_broken", self.broken))
        if self.lost_s is not None:  # the rest follows from it
            gone = f"the tab has been gone for {self.lost_s:.0f} s ({self.lost_why})"
            found.append(
                Reason("tab_lost", f"{gone}; looking for it") if self.lost_s <= TAB_BACK_S
                else Reason("tab_gone", f"{gone}; vestpy carries on once the market's trade page is open and logged in")
            )
            return found
        if self.book_off:
            found.append(Reason("book_off", "the page stopped sending the bid/ask, as it does when it leaves the trade page"))
        if self.account and self.down_s is not None:
            found.append(Reason("reconnecting", "the page has its account socket back; checking the account against"
                                " what Vest lists" if self.checking else f"the page lost its account socket"
                                f" {self.down_s:.0f} s ago; waiting for it to reconnect"))
        elif self.account and self.account_quiet_s is None:
            found.append(Reason("no_account", "the account socket hasn't opened yet"))
        elif self.account and self.account_quiet_s is not None and self.account_quiet_s > QUIET_AFTER_S:
            found.append(Reason("account_quiet", f"the account socket has been silent for {self.account_quiet_s:.0f} s"))
        if self.book_age_s is None:
            found.append(Reason("no_book", "no bid/ask yet"))
        elif self.book_age_s > BOOK_MAX_AGE_S:
            found.append(Reason("book_stale", f"the bid/ask is {self.book_age_s:.1f} s old"))
        return found


class LiveFeed(TabReader):
    commands = (*TabReader.commands, "Page.reload")

    def __init__(
        self,
        target: Target,
        market: Market,
        *,
        connect: Callable[[str], CdpSession] = connect_session,
        clock: Callable[[], float] = time.monotonic,
        emit: Callable[[Event], None] = lambda _e: None,
        on_change: Callable[[], None] = lambda: None,
        account: bool = True,
        prices: PriceStream | None = None,
        reload: bool | None = None,
        reattach: bool = False,
    ) -> None:
        super().__init__(target, connect)
        if not (account if reload is None else reload):
            self.commands = TabReader.commands
        self._clock = clock
        self._emit = emit
        self._on_change = on_change
        self._market = market
        self._account = account
        self.prices = prices
        self._channels = Channels()
        self._downloads = Downloads(lambda url: True if self._wants_candles(url) else None, self._candles)
        self._reloads = [
            Downloads(lambda url: self._reload_under(url, POSITIONS), self._positions),
            Downloads(lambda url: self._reload_under(url, RESTING), self._resting),
        ] if account else []
        self._market_prefix = f"{market.symbol}@"
        self._private: str | None = None
        self._private_at: float | None = None  # set when the account socket opens
        self._down_at: float | None = None  # when the page lost its account socket; None while it has one
        self._back: str | None = None  # the newest account socket the page opened since, while it stays open
        self._listed: list[Listed] | None = None  # what the page reloaded since `_back` opened
        self._resting_count: int | None = None
        self._differed: Verdict | None = None  # the last check that found differences, to see them twice
        self._pending: Verdict | None = None  # changes to make once the trader confirms the page's account
        self.resyncs = 0  # times the account was believed again after the page reconnected
        self._book_at: float | None = None  # set with the first bid/ask
        self._book_off = False
        self._changed = threading.Condition()
        self.state = AccountState()
        self.book: TopOfBook | None = None
        self.broken: str | None = None
        self._chrome_wall_s: float | None = None  # this machine's wall clock minus Chrome's monotonic one
        self.tab_lost = False  # the tab is gone (see `ended`): nothing may touch the page until there is one again
        self._reattach = reattach
        self._lost: LostTab | None = None  # with `reattach`, while there is no tab
        self._tabs: queue.SimpleQueue[Target] = queue.SimpleQueue()  # the tab to attach to next
        self._offered = False  # one is on its way
        self._attached_at = -math.inf  # when it last attached to a tab again
        self._new_tab = False  # attached again, and the account not confirmed on that page yet

    def vitals(self) -> Vitals:
        """How the feed is doing, read without the lock: each value is one attribute, written whole."""
        broken, book_at, account_at, down_at = self.broken, self._book_at, self._private_at, self._down_at
        lost = self._lost
        now = self._clock()
        return Vitals(
            broken=broken,
            book_age_s=None if book_at is None else now - book_at,
            account_quiet_s=None if account_at is None else now - account_at,
            book_off=self._book_off,
            account=self._account,
            down_s=None if down_at is None else now - down_at,
            checking=self._back is not None,
            prices=() if self.prices is None else tuple(self.prices.reasons()),
            lost_s=None if lost is None else now - lost.at,
            lost_why="" if lost is None else lost.why if lost.trouble is None else f"{lost.why}; {lost.trouble}",
        )

    @property
    def book_off(self) -> bool:
        """The page dropped the bid/ask: it has left the trade page. Takes no lock."""
        return self._book_off

    def problem(self) -> str | None:
        """Why the feed can't be trusted right now, or None. The price stream's reasons don't count."""
        found = self.vitals().reasons()
        return found[0].words if found else None

    def account_problem(self) -> str | None:
        """Why the account's messages can't be trusted right now, or None."""
        found = [r for r in self.vitals().reasons() if r.code in ACCOUNT]
        return found[0].words if found else None

    def look[T](self, at: Callable[[], T]) -> T:
        """Read several things without one changing underneath."""
        with self._changed:
            return at()

    def wait_for[T](self, find: Callable[[], T | None], timeout_s: float) -> T | None:
        """What `find` returns once it isn't None, or None at the timeout, or if the feed breaks or
        loses its tab."""
        with self._changed:
            self._changed.wait_for(lambda: self.broken is not None or self.tab_lost or find() is not None, timeout_s)
            return find()

    def run(self) -> None:
        super().run()
        while self._lost is not None and (target := self._next_tab()) is not None:
            self.target = target
            super().run()

    def _next_tab(self) -> Target | None:
        while not self._stopping.is_set():
            try:
                return self._tabs.get(timeout=0.5)
            except queue.Empty:
                pass
        return None

    @property
    def wants_tab(self) -> bool:
        """The tab is lost, and `attach` would be heard. Takes no lock."""
        return self._lost is not None and not self._offered and self.broken is None

    @property
    def new_tab(self) -> bool:
        """It attached to a tab again, and the trader hasn't confirmed the account it shows. Takes no lock."""
        return self._new_tab

    def attach(self, target: Target) -> None:
        """Carry on with this tab in place of the lost one."""
        self._offered = True
        self._tabs.put(target)

    def cant_attach(self, trouble: str | None) -> None:
        """Why the tab can't be attached to again yet, for `Trader.health()`."""
        with self._changed:
            if self._lost is not None:
                self._lost = replace(self._lost, trouble=trouble)

    def attached(self) -> None:
        with self._changed:
            if self._lost is None:
                return  # the first tab
            self._lost, self._offered, self.tab_lost = None, False, False
            self._attached_at = self._clock()
            self._changed.notify_all()
        self._on_change()

    def _lose(self, why: str) -> None:
        """Keep what is known of the account, and drop all that belonged to the tab."""
        with self._changed:
            now = self._clock()
            self._lost = LostTab(now, why) if self._lost is None else replace(self._lost, trouble=why)
            self.tab_lost = self._new_tab = True
            self._down_at = now if self._down_at is None else self._down_at
            self._private = self._back = self._listed = self._resting_count = None
            self._differed = self._pending = None
            self._book_at = self._chrome_wall_s = None  # a price from before is never fresh
            self._offered = False
            self._downloads.forget()
            for reload in self._reloads:
                reload.forget()
            self._changed.notify_all()
        self._channels_changed(self._channels.reset())
        self._on_change()

    def ended(self, why: str) -> None:
        """With `reattach` any end but a stop is waited out. Without, only a tab that detached,
        crashed or is no longer listed is lost: when just this reader's own connection drops, the
        page may still take clicks."""
        if self._reattach and self.broken is None and why != STOPPED:
            self._lose(why)
            return
        self.tab_lost = why in DETACHED or (why not in (STOPPED, LEFT_VEST) and not still_listed(self.target))
        self._break(f"lost the tab ({why})")

    def _break(self, why: str) -> None:
        with self._changed:
            self.broken = self.broken or why
            self._changed.notify_all()
        self._on_change()

    def received(self, message: dict[str, object]) -> None:
        method, p = message.get("method"), params(message)
        if method in CHROME_CLOCK:
            self._chrome_clock(p)
        if method == "Network.webSocketCreated":
            if self._account and str(p.get("url", "")).partition("?")[0].endswith(PRIVATE_PATH):
                self._private_opened(str(p.get("requestId", "")))
        elif method == "Network.webSocketClosed":
            socket = str(p.get("requestId", ""))
            if self._private is not None and socket == self._private:
                self._went_down()
            elif socket == self._back:
                self._back = self._pending = None  # a try that failed: the page tries again
            self._channels_changed(self._channels.closed(socket))
        elif method == "Page.frameNavigated" and "parentId" not in child(p, "frame"):
            self._channels_changed(self._channels.reset())
        elif (sent := sent_text(message)) is not None:
            self._channels_changed(self._channels.sent(*sent))
        elif (frame := received_text(message)) is not None:
            self._frame(*frame, chrome_ms=self._chrome_ms(p))
        else:
            self._downloads.received(message, self.session)
            for reload in self._reloads:
                reload.received(message, self.session)
        self._give_up_if_long()
        self._tell_prices(lambda prices: prices.tick())

    def idle(self, session: CdpSession) -> None:
        self._give_up_if_long()
        self._tell_prices(lambda prices: prices.tick())

    def _wants_candles(self, url: str) -> bool:
        prices = self.prices
        if prices is None or prices.broken is not None:
            return False
        try:
            return prices.wants_candles(url)
        except Exception:
            return False

    def _candles(self, body: str | None, failed: str | None, _: bool) -> None:
        self._tell_prices(lambda prices: prices.candles(body, failed))
        with self._changed:  # connect waits for it
            self._changed.notify_all()

    def _private_opened(self, socket: str) -> None:
        with self._changed:
            if self._private is None and self._down_at is None:  # the first, as the tab loads
                self._private, self._private_at = socket, self._clock()
            else:  # the page is reconnecting, and this one may stay open
                self._down_at = self._clock() if self._down_at is None else self._down_at
                self._private, self._back, self._listed, self._resting_count = None, socket, None, None
                self._differed = self._pending = None
            self._changed.notify_all()
        self._on_change()

    def _went_down(self) -> None:
        with self._changed:
            self._private = None
            self._down_at = self._clock() if self._down_at is None else self._down_at
            self._changed.notify_all()
        self._on_change()

    def _carry_on(self, verdict: Verdict) -> None:
        """Under the lock: the account is the feed's again."""
        settle(self.state, verdict)
        down_s = self._clock() - (self._down_at or self._clock())
        self._private, self._private_at = self._back, self._clock()
        self._back = self._down_at = self._differed = self._pending = None
        self.resyncs += 1
        self._emit(Resynced(verdict.gone, tuple(e.position for e in verdict.found), down_s))

    @property
    def pending(self) -> Verdict | None:
        """What a reconnect found, held until the trader confirms the page shows its account
        (`account_confirmed`, `account_refused`): positions to close or take in, or on a new tab the
        first look, whatever it says, since it may have opened on another account. Takes no lock."""
        return self._pending

    def account_confirmed(self, verdict: Verdict) -> None:
        with self._changed:
            if verdict is not self._pending or self.broken is not None:
                return  # a newer try, or too late
            first_look, self._new_tab = self._new_tab, False
            if first_look and not verdict.same:  # believed once the next reloads show it too
                self._differed, self._pending = verdict, None
            else:
                self._carry_on(verdict)
            self._changed.notify_all()
        self._check()  # the next reloads may have come while the trader looked
        self._on_change()

    def account_refused(self, why: str) -> None:
        """The page shows another account. With `reattach` the tab is let go until it shows the right one."""
        if self._reattach:
            self._pending = None
            self.let_go(why)
        else:
            self._break(why)

    @property
    def reconnecting(self) -> bool:
        """The page lost its account socket, and the account hasn't been checked since. Not once
        broken: then only a person can tell. Takes no lock."""
        return self._down_at is not None and self.broken is None

    def _give_up_if_long(self) -> None:
        down_at = self._down_at
        if down_at is None or self.broken is not None:
            return
        if self._clock() - max(down_at, self._attached_at) > RECONNECT_S:
            self._break(f"the page didn't get its account socket back within {RECONNECT_S / 60:.0f} min")

    def _reload_under(self, url: str, path: str) -> str | None:
        """The socket a reload of `path` is asked under, or None if it isn't wanted."""
        parts = urlsplit(url)
        if parts.path != path or not (parts.hostname or "").endswith(".vestmarkets.com"):
            return None
        return self._back

    def _positions(self, body: str | None, failed: str | None, back: str) -> None:
        if body is None or back != self._back:
            return  # a load that failed or was refused, or one asked before this socket: the page loads them again
        try:
            self._listed = listed_positions(body)
        except UnexpectedShape as e:
            self._break(f"can't read Vest's positions after the reconnect ({e})")
            return
        self._check()

    def _resting(self, body: str | None, failed: str | None, back: str) -> None:
        if body is None or back != self._back:
            return
        try:
            self._resting_count = resting_orders(body)
        except UnexpectedShape as e:
            self._break(f"can't read Vest's orders after the reconnect ({e})")
            return
        self._check()

    def _check(self) -> None:
        """With both reloads in, believe the account again if it matches. A difference counts only
        when the next reloads show it too: a fill can land between a reload and its message."""
        wrong: tuple[str, ...] = ()
        with self._changed:
            listed, resting, back, down_at = self._listed, self._resting_count, self._back, self._down_at
            if listed is None or resting is None or back is None or down_at is None or self._pending is not None:
                return
            self._listed, self._resting_count = None, None
            verdict = check(self.state, listed, resting)
            if self._new_tab:
                self._pending = verdict
            elif not verdict.same and (self._differed is None or verdict.key() != self._differed.key()):
                self._differed = verdict
                return
            elif verdict.wrong:
                wrong = verdict.wrong
            elif verdict.same:
                self._carry_on(verdict)
            else:  # a tab switched to another account would reload that account's: the trader looks first
                self._pending = verdict
            self._changed.notify_all()
        if wrong:
            self._break(f"after the reconnect, {'; '.join(wrong)}")
        else:
            self._on_change()

    def _channels_changed(self, changed: bool) -> None:
        if not changed:
            return
        self._book_off = self._channels.state(self._market.book_channel) is False
        self._tell_prices(lambda prices: prices.channels(self._channels))
        self._on_change()

    def _tell_prices(self, tell: Callable[[PriceStream], None]) -> None:
        """Whatever goes wrong in the price stream stops it, never the feed."""
        prices = self.prices
        if prices is None or prices.broken is not None:
            return
        try:
            tell(prices)
        except Exception as e:
            prices.broken = f"the price stream failed ({type(e).__name__}: {e}) and has stopped"
            self._emit(Note(f"prices: {prices.broken}"))

    def _chrome_clock(self, p: dict[str, object]) -> None:
        wall, ts = p.get("wallTime"), p.get("timestamp")
        if _seconds(wall) and _seconds(ts):
            self._chrome_wall_s = float(cast(float, wall)) - float(cast(float, ts))

    def _chrome_ms(self, p: dict[str, object]) -> int | None:
        """When Chrome received a frame, on this machine's wall clock: None until Chrome's clock is known."""
        ts, offset = p.get("timestamp"), self._chrome_wall_s
        if offset is None or not _seconds(ts):
            return None
        return round((float(cast(float, ts)) + offset) * 1000)

    def _frame(self, socket: str, payload: str, *, chrome_ms: int | None = None) -> None:
        if socket == self._private:
            with self._changed:
                self._private_at = self._clock()
        try:
            parsed: object = json.loads(payload)
        except ValueError:
            return
        if not isinstance(parsed, dict):
            return
        msg = cast(dict[str, object], parsed)
        channel = msg.get("channel")
        if isinstance(channel, str):
            self._channels_changed(self._channels.received(socket, channel))
        try:
            if channel == CHANNEL:
                update = parse_account(msg)
                if self._new_tab and update.account_id != self.state.account_id:
                    return  # maybe another account's page: until the trader has looked, only the known account counts
                with self._changed:
                    events = reported(self.state, update)
                    self.state.apply(update)
                    for event in events:
                        self._emit(event)
                    self._changed.notify_all()
                self._on_change()
            elif channel == self._market.book_channel:
                top = parse_depth(self._market.symbol, msg)
                if top is not None:
                    with self._changed:
                        self.book, self._book_at = top, self._clock()
                        self._changed.notify_all()
                    self._on_change()
                    self._tell_prices(lambda prices: prices.book(top, chrome_ms))
        except UnexpectedShape as e:
            self._break(f"can't read a {channel} message ({e})")
            return
        if isinstance(channel, str) and channel.startswith(self._market_prefix) and channel != self._market.book_channel:
            self._tell_prices(lambda prices: prices.frame(channel, msg))


def _seconds(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)

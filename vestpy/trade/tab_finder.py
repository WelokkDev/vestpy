"""Finds the market's tab again once the trader has lost it, from the page's thread between calls.

It looks every LOOK_EVERY_S for as long as it takes: a tab reopened by hand is taken, and one
that isn't back OPEN_AFTER_S after the loss, or after Chrome is running again, is opened, once per
loss. A crashed tab, which Chrome still lists, is reloaded after as long. Before the feed attaches,
the page must show the trader's account; the feed then refreshes the tab and checks the account
against what Vest lists (`vestpy.trade.resync`).
"""

from __future__ import annotations

import time
from collections.abc import Callable

from vestpy.cdp import ORIGIN, Target, list_targets, open_tab, reload_tab
from vestpy.trade.events import Event, Note
from vestpy.trade.feed import LiveFeed
from vestpy.trade.form import FormError, OrderForm
from vestpy.trade.page import PageLink, tabs_on
from vestpy.trade.rules import Refused

LOOK_EVERY_S = 1.0
OPEN_AFTER_S = 10.0  # long enough to reopen it by hand first: two tabs would be refused
SETTLE_S = 3.0  # after a switch of account: a refresh right after one can undo it
LOADED_MS = 2_000  # how long one look waits for the page's figures


class TabFinder:
    def __init__(
        self,
        feed: LiveFeed,
        form: OrderForm,
        link: PageLink,
        emit: Callable[[Event], None],
        *,
        port: int,
        market: str,
        account: str,
        tabs: Callable[[int], list[Target]] = list_targets,
        open_page: Callable[[str, int], None] = open_tab,
        reload: Callable[[Target], None] = reload_tab,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._feed = feed
        self._form = form
        self._link = link
        self._emit = emit
        self._port = port
        self._market = market
        self._account = account
        self._tabs = tabs
        self._open_page = open_page
        self._reload = reload
        self._clock = clock
        self._looking = False  # while there is no tab
        self._looked = 0.0
        self._missing_since: float | None = None  # when a running Chrome was first seen without the tab
        self._silent_since: float | None = None  # when the tab Chrome lists first didn't answer
        self._opened = False
        self._on: str | None = None  # the tab the form is on already, so waiting for a login doesn't link again
        self._told: str | None = None
        self._wrong_at: float | None = None  # when the page last showed another account

    def keep(self) -> None:
        if not self._feed.tab_lost:
            self._looking = False
            return
        if not self._feed.wants_tab:
            return
        now = self._clock()
        if not self._looking:
            self._looking, self._opened = True, False
            self._missing_since = self._silent_since = self._on = self._told = self._wrong_at = None
        elif now - self._looked < LOOK_EVERY_S:
            return
        self._looked = now
        try:
            target = self._find(now)
            if target is not None:
                self._take(target, now)
        except OSError:
            self._trouble("Chrome isn't answering: is Vest Chrome open?")
        except Refused as e:
            self._trouble(str(e))
        except Exception as e:
            self._on = None  # link again: a crash kills the page it was on, and a reloaded tab keeps its id
            self._trouble(str(e).splitlines()[0] if str(e) else type(e).__name__)

    def _find(self, now: float) -> Target | None:
        try:
            found = tabs_on(self._tabs(self._port), self._market)
        except OSError:
            self._missing_since = None
            raise
        if len(found) > 1:
            raise Refused(f"{len(found)} tabs are on {self._market}: close all but one")
        if found:
            self._missing_since = None
            return found[0]
        if self._missing_since is None:
            self._missing_since = now
        if now - self._missing_since >= OPEN_AFTER_S and not self._opened:
            self._missing_since = now  # a try that fails is made again after as long
            self._open_page(f"{ORIGIN}/trade/{self._market}", self._port)
            self._opened = True
            self._emit(Note(f"the tab is gone, so vestpy opened {self._market} again"))
        return None

    def _take(self, target: Target, now: float) -> None:
        if self._on != target.id:
            try:
                page = self._link.page(target.url)
            except Refused:
                self._reload_if_long(target, now)
                raise Refused("the tab isn't answering: reload it if it has crashed") from None
            self._silent_since = None
            self._form.use(page)
            self._on = target.id
        try:
            self._form.wait_loaded(LOADED_MS)
        except FormError:
            raise Refused("the page doesn't show the account yet: is it logged in?") from None
        shown = self._form.account()
        if not shown.endswith(self._account):
            self._wrong_at = self._clock()
            raise Refused(f"the page shows {shown!r}, not {self._account!r}: switch it back")
        if self._wrong_at is not None and self._clock() - self._wrong_at < SETTLE_S:
            return
        self._emit(Note("found the tab again; refreshing it to check the account"))
        self._feed.attach(target)

    def _reload_if_long(self, target: Target, now: float) -> None:
        if self._silent_since is None:
            self._silent_since = now
        elif now - self._silent_since >= OPEN_AFTER_S:
            self._silent_since = now
            self._reload(target)
            self._emit(Note("the tab wasn't answering, so vestpy reloaded it"))

    def _trouble(self, words: str) -> None:
        self._feed.cant_attach(words)
        if words != self._told:
            self._told = words
            self._emit(Note(f"can't use the tab yet: {words}"))

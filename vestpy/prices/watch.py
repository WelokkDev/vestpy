"""Prices only, from the Vest tab open in Vest Chrome: no login, no orders, nothing written."""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass

from vestpy.cdp import DEBUG_PORT, list_targets
from vestpy.markets import Market
from vestpy.prices.keeper import TradesTab
from vestpy.prices.stream import PriceStream, settings
from vestpy.trade.events import Emitter, Event, Note, print_event
from vestpy.trade.feed import LiveFeed
from vestpy.trade.form import OrderForm
from vestpy.trade.health import Health, Reason, assess
from vestpy.trade.health_watch import HealthWatch
from vestpy.trade.page import PageLink, find_tab, look_up, open_form
from vestpy.trade.page_thread import PageThread
from vestpy.trade.rules import Refused
from vestpy.trade.tab_hold import trader_on

BUSY_AFTER_S = 10.0


@dataclass(frozen=True, slots=True)
class Watching:
    stream: PriceStream
    feed: LiveFeed
    page_thread: PageThread | None  # None unless it clicks the Trades tab
    market: Market  # as Vest's list gave it

    def health(self) -> Health:
        """The stream's reasons count in `state` here, and are in `prices` too. Takes no lock."""
        vitals = self.feed.vitals()
        page = self.page_thread
        stopped = [] if page is None or page.running() else [Reason("page_stopped", "the page's thread isn't running")]
        return assess(
            [*stopped, *vitals.reasons(), *vitals.prices],
            working=None,
            book_age_s=vitals.book_age_s,
            account_quiet_s=None,
            busy=None if page is None else page.busy(),
            busy_after_s=BUSY_AFTER_S,
            prices=vitals.prices,
        )

    def ended(self) -> str | None:
        """Why nothing more will come, or None."""
        return self.feed.broken or self.stream.broken


@contextmanager
def watch(
    prices: str,
    *,
    chart: str | None = None,
    history: bool = False,
    market: str = "NAS100-PERP",
    port: int = DEBUG_PORT,
    on_event: Callable[[Event], None] = print_event,
) -> Generator[Watching]:
    """Watch `prices`: "ticks", or bars such as "1s" or "5m" (see `vestpy.prices.stream`), and the
    chart's candles at `chart` beside them.

    `market` is named as the page shows it. The tab is refreshed once to read the market from
    Vest's list (`look_up`), and once more with `history`. A refresh could land in the middle of
    a trader's click on the same tab, so while one is connected (`vestpy.trade.tab_hold`) this
    refuses. It never refreshes after that: chart candles missed while the page reconnects are
    filled only if the page loads them again by itself, and told as `Missing` otherwise.
    `on_event` runs on vestpy's threads: keep it quick.
    """
    chosen, extra = settings(prices, chart)
    assert chosen is not None
    emit = Emitter(on_event)
    target = find_tab(list_targets(port), market)
    if (trader := trader_on(port, market)) is not None:
        raise Refused(
            f"a trader ({trader}) is connected to this tab, and a price watch refreshes it:"
            " get prices from that trader (connect(prices=...)), or stop it first"
        )
    watched = look_up(target, market)
    stream = PriceStream(chosen, watched, emit, history=history, chart=extra)
    page_thread = PageThread() if chosen.needs_trades else None
    reload = not stream.history_done
    feed = LiveFeed(
        target, watched, account=False, prices=stream, emit=emit, reload=reload,
        on_change=(lambda: None) if page_thread is None else page_thread.wake,
    )
    cleanup = ExitStack()
    form: OrderForm | None = None
    try:
        if page_thread is not None:
            page_thread.start()
            try:
                form = page_thread.run(lambda: open_form(PageLink(port, cleanup), target.url), doing="attaching Playwright")
            except ImportError:
                emit(Note("prices: Playwright isn't installed (uv sync --extra trade): keep the page's Trades tab showing yourself"))
            except Exception as e:  # prices don't need Playwright
                emit(Note(f"prices: can't drive the page ({type(e).__name__}: {e}): keep its Trades tab showing yourself"))
        feed.start()
        # Unlike connect, no waiting for a first price: a quiet market can send none for minutes.
        emit(Note(f"prices: {stream}, from {target.url}; nothing written anywhere"))
        if reload:
            emit(Note("prices: reloaded the tab, to read the candles its chart loads"))
        if form is not None and page_thread is not None:
            keeper = TradesTab(stream, form.show_trades, emit, may_click=lambda: not feed.book_off)
            page_thread.run(keeper.keep, doing="showing the Trades tab")
            page_thread.idle, page_thread.idle_doing = keeper.keep, "the Trades tab"
        watching = Watching(stream, feed, page_thread, watched)
        health = HealthWatch(watching.health, emit)
        health.start()
        try:
            yield watching
        finally:
            health.stop()
    finally:
        try:
            if page_thread is not None and page_thread.running():
                page_thread.idle = lambda: None  # an idle step runs after this job: not on a stopped Playwright
                page_thread.run(cleanup.close)
        finally:
            if page_thread is not None:
                page_thread.stop()
            feed.stop()
            if feed.ident is not None:
                feed.join(5)

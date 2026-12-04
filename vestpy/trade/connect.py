"""Connect a Trader to the Vest tab open in Vest Chrome."""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from urllib.parse import urlsplit

from vestpy.cdp import DEBUG_HOST, DEBUG_PORT, ORIGIN, Target, list_targets, on_vest
from vestpy.markets import NQ, Market
from vestpy.trade.events import Connected, Emitter, Event, Note, print_event
from vestpy.trade.feed import LiveFeed
from vestpy.trade.form import OrderForm
from vestpy.trade.health_watch import HealthWatch
from vestpy.trade.page_thread import PageThread
from vestpy.trade.rules import Limits, Refused, trading
from vestpy.trade.trader import Trader

READY_S = 30.0


def find_tab(targets: list[Target], market: Market) -> Target:
    """The one tab on this market's trade page. Two would be ambiguous, so it refuses."""
    pages = trading(market).pages
    found = [t for t in targets if on_vest(t.url) and urlsplit(t.url).path.rstrip("/") in pages]
    if len(found) != 1:
        raise Refused(f"expected one tab on {ORIGIN}{pages[0]}, found {len(found)}")
    return found[0]


def _open_form(port: int, url: str, cleanup: ExitStack) -> OrderForm:
    """Start Playwright on the page's thread and find the tab: it may only be used from there."""
    from playwright.sync_api import sync_playwright

    playwright = sync_playwright().start()
    cleanup.callback(playwright.stop)
    browser = playwright.chromium.connect_over_cdp(f"http://{DEBUG_HOST}:{port}", no_defaults=True, is_local=True, timeout=10_000)
    pages = [page for context in browser.contexts for page in context.pages if page.url == url]
    if len(pages) != 1:
        raise Refused(f"expected one page on that tab, found {len(pages)}")
    return OrderForm(pages[0])


@contextmanager
def connect(
    limits: Limits,
    *,
    live: bool = False,
    market: Market = NQ,
    port: int = DEBUG_PORT,
    on_event: Callable[[Event], None] = print_event,
) -> Generator[Trader]:
    """Attach to your own logged-in tab and refresh it once.

    `on_event` hears every event, on vestpy's threads: see `vestpy.trade.events`. That
    includes HealthChanged, from a watch on `trader.health()`: see `vestpy.trade.health_watch`.
    Leaving drops a stop entry that is still waiting, and closes nothing.
    """
    emit = Emitter(on_event)
    target = find_tab(list_targets(port), market)
    page_thread = PageThread()
    feed = LiveFeed(target, market, emit=emit, on_change=page_thread.wake)
    cleanup = ExitStack()
    page_thread.start()
    try:
        form = page_thread.run(lambda: _open_form(port, target.url, cleanup))
        feed.start()
        if feed.wait_for(lambda: feed.problem() is None or None, READY_S) is None:
            raise Refused(f"the page isn't ready: {feed.problem()}")
        page_thread.run(form.wait_loaded)
        trader = Trader(form, feed, limits, market, page_thread=page_thread, live=live, emit=emit)
        emit(Connected(page_thread.run(form.account), live))
        watch = HealthWatch(trader.health, emit)
        watch.start()
        try:
            yield trader
        finally:
            watch.stop()  # leaving on purpose isn't news
            try:
                trader.leave()
            except Exception as e:  # don't hide why the caller is leaving
                emit(Note(f"leaving didn't work ({type(e).__name__}: {e}); check the form on the page"))
    finally:
        try:
            page_thread.run(cleanup.close)
        finally:
            page_thread.stop()
            feed.stop()
            if feed.ident is not None:
                feed.join(5)

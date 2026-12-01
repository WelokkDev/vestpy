"""Connect a Trader to the Vest tab open in Vest Chrome."""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from urllib.parse import urlsplit

from vestpy.cdp import DEBUG_HOST, DEBUG_PORT, ORIGIN, Target, list_targets, on_vest
from vestpy.markets import NQ, Market
from vestpy.session import log as print_log
from vestpy.trade.feed import LiveFeed
from vestpy.trade.form import OrderForm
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


@contextmanager
def connect(
    limits: Limits,
    *,
    live: bool = False,
    market: Market = NQ,
    port: int = DEBUG_PORT,
    log: Callable[[str], None] = print_log,
) -> Generator[Trader]:
    """Attach to your own logged-in tab and refresh it once. Leaving closes nothing."""
    from playwright.sync_api import sync_playwright

    target = find_tab(list_targets(port), market)
    feed = LiveFeed(target, market)
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://{DEBUG_HOST}:{port}", no_defaults=True, is_local=True, timeout=10_000)
        pages = [page for context in browser.contexts for page in context.pages if page.url == target.url]
        if len(pages) != 1:
            raise Refused(f"expected one page on that tab, found {len(pages)}")
        feed.start()
        try:
            if feed.wait_for(lambda: feed.problem() is None or None, READY_S) is None:
                raise Refused(f"the page isn't ready: {feed.problem()}")
            form = OrderForm(pages[0])
            form.wait_loaded()
            log(f"connected to {form.account()} ({'LIVE' if live else 'dry run'})")
            yield Trader(form, feed, limits, market, live=live, log=log)
        finally:
            feed.stop()
            feed.join(5)

"""Find the market's tab in Vest Chrome, and drive it with Playwright."""

from __future__ import annotations

from contextlib import ExitStack
from urllib.parse import urlsplit

from vestpy.cdp import DEBUG_HOST, ORIGIN, Target, on_vest
from vestpy.markets import Market
from vestpy.trade.form import OrderForm
from vestpy.trade.rules import Refused, trading


def find_tab(targets: list[Target], market: Market) -> Target:
    """The one tab on this market's trade page. Two would be ambiguous, so it refuses."""
    pages = trading(market).pages
    found = [t for t in targets if on_vest(t.url) and urlsplit(t.url).path.rstrip("/") in pages]
    if len(found) != 1:
        raise Refused(f"expected one tab on {ORIGIN}{pages[0]}, found {len(found)}")
    return found[0]


def open_form(port: int, url: str, cleanup: ExitStack) -> OrderForm:
    """Start Playwright on the page's thread and find the tab: it may only be used from there."""
    from playwright.sync_api import sync_playwright

    playwright = sync_playwright().start()
    cleanup.callback(playwright.stop)
    browser = playwright.chromium.connect_over_cdp(f"http://{DEBUG_HOST}:{port}", no_defaults=True, is_local=True, timeout=10_000)
    pages = [page for context in browser.contexts for page in context.pages if page.url == url]
    if len(pages) != 1:
        raise Refused(f"expected one page on that tab, found {len(pages)}")
    return OrderForm(pages[0])

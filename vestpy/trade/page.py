"""Find the market's tab in Vest Chrome, learn the market from Vest's own list, and drive the
tab with Playwright."""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import ExitStack
from urllib.parse import urlsplit

from vestpy.cdp import DEBUG_HOST, ORIGIN, CdpSession, TabReader, Target, connect_session, on_vest
from vestpy.downloads import Downloads
from vestpy.fields import UnexpectedShape
from vestpy.markets import Market, from_list
from vestpy.trade.form import OrderForm
from vestpy.trade.rules import Refused

MARKET_LIST = "/v3/exchangeInfo"
LIST_WAIT_S = 15.0


def find_tab(targets: list[Target], name: str) -> Target:
    """The one tab on the trade page of the market the page shows as `name`. Two would be
    ambiguous, so it refuses."""
    page = f"/trade/{name}"
    found = [t for t in targets if on_vest(t.url) and urlsplit(t.url).path.rstrip("/") == page]
    if len(found) != 1:
        raise Refused(f"expected one tab on {ORIGIN}{page}, found {len(found)}")
    return found[0]


def _is_market_list(url: str) -> bool:
    parts = urlsplit(url)
    return parts.path == MARKET_LIST and (parts.hostname or "").endswith(".vestmarkets.com")


class _MarketList(TabReader):
    """Refreshes the tab once and reads back the market list the page downloads as it loads."""

    commands = (*TabReader.commands, "Page.reload")

    def __init__(self, target: Target, connect: Callable[[str], CdpSession]) -> None:
        super().__init__(target, connect)
        self._downloads = Downloads(lambda url: True if _is_market_list(url) else None, lambda body, failed, _: self._got(body, failed))
        self.done = threading.Event()
        self.body: str | None = None
        self.failed: str | None = None

    def received(self, message: dict[str, object]) -> None:
        self._downloads.received(message, self.session)

    def ended(self, why: str) -> None:
        self._got(None, f"lost the tab ({why})")

    def _got(self, body: str | None, failed: str | None) -> None:
        if not self.done.is_set():
            self.body, self.failed = body, failed
            self.done.set()
        self.stop()


def look_up(
    target: Target,
    name: str,
    *,
    connect: Callable[[str], CdpSession] = connect_session,
    wait_s: float = LIST_WAIT_S,
) -> Market:
    """The market the page shows as `name`, from the list the page downloads when the tab is
    refreshed: read back from Chrome, so nothing is asked of Vest. Refused if Vest lists no
    such market, or the list doesn't come."""
    reader = _MarketList(target, connect)
    reader.start()
    came = reader.done.wait(wait_s)
    reader.stop()
    reader.join(5)
    if reader.body is None:
        why = reader.failed if came else f"none within {wait_s:g} s"
        raise Refused(f"couldn't read Vest's market list from the page ({why})")
    try:
        market = from_list(reader.body, name)
    except UnexpectedShape as e:
        raise Refused(f"Vest's market list doesn't read as expected ({e})") from None
    if market is None:
        raise Refused(f"Vest has no market {name}")
    return market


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

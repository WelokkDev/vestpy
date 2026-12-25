"""Find the market's tab in Vest Chrome, learn the market from Vest's own list, and drive the
tab with Playwright."""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import ExitStack
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from vestpy.cdp import DEBUG_HOST, ORIGIN, CdpSession, TabReader, Target, connect_session, on_vest
from vestpy.downloads import Downloads
from vestpy.fields import UnexpectedShape
from vestpy.markets import Market, from_list
from vestpy.trade.form import OrderForm
from vestpy.trade.rules import Refused

if TYPE_CHECKING:
    from playwright.sync_api import Browser, Page, Playwright

MARKET_LIST = "/v3/exchangeInfo"
LIST_WAIT_S = 15.0


def tabs_on(targets: list[Target], name: str) -> list[Target]:
    """The tabs on the trade page of the market the page shows as `name`."""
    page = f"/trade/{name}"
    return [t for t in targets if on_vest(t.url) and urlsplit(t.url).path.rstrip("/") == page]


def find_tab(targets: list[Target], name: str) -> Target:
    """The one tab on that market's trade page. Two would be ambiguous, so it refuses."""
    found = tabs_on(targets, name)
    if len(found) != 1:
        raise Refused(f"expected one tab on {ORIGIN}/trade/{name}, found {len(found)}")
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


class PageLink:
    """Playwright's connection to Chrome, made again for each tab: a connection is lost with its
    Chrome, but Playwright itself can start only once on a thread. Page's thread only."""

    def __init__(self, port: int, cleanup: ExitStack) -> None:
        self._port = port
        self._cleanup = cleanup
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None

    def page(self, url: str) -> Page:
        """The one page on `url`."""
        if self._playwright is None:
            from playwright.sync_api import sync_playwright

            self._playwright = sync_playwright().start()
            self._cleanup.callback(self._playwright.stop)
        old, self._browser = self._browser, None
        if old is not None and old.is_connected():
            old.close()  # drops the connection only: Chrome and its tabs stay
        self._browser = self._playwright.chromium.connect_over_cdp(
            f"http://{DEBUG_HOST}:{self._port}", no_defaults=True, is_local=True, timeout=10_000
        )
        pages = [page for context in self._browser.contexts for page in context.pages if page.url == url]
        if len(pages) != 1:
            raise Refused(f"expected one page on that tab, found {len(pages)}")
        return pages[0]


def open_form(link: PageLink, url: str) -> OrderForm:
    """The order form of the tab on `url`, on the page's thread."""
    return OrderForm(link.page(url))

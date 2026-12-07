"""Markets to trade come from the list Vest's page downloads, never from a table of our own."""

from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal

import pytest
from rig import LIMITS, MARKET_LIST, TAB, listed

from vestpy.fields import UnexpectedShape
from vestpy.markets import Trading, from_list
from vestpy.messages import TopOfBook
from vestpy.trade import Entry, Refused
from vestpy.trade.page import look_up
from vestpy.trade.rules import worst_loss

D = Decimal
GATEWAY = "https://api-gateway.hz.vestmarkets.com"


def test_a_market_is_found_by_the_name_the_page_shows_with_all_trading_needs() -> None:
    nq, btc = listed("NAS100-PERP"), listed("BTC-PERP")
    assert (nq.symbol, nq.book_step, nq.book_channel) == ("NDX-USD-PERP", "0.25", "NDX-USD-PERP@depth_0.25")
    assert nq.trading == Trading(("/trade/NAS100-PERP",), "NAS100-PERP", D("0.0001"), D("0.000025"))
    assert (btc.symbol, btc.book_step) == ("BTC-PERP", "0.1")
    assert btc.trading == Trading(("/trade/BTC-PERP",), "BTC-PERP", D("0.0001"), D("0.0001"))


@pytest.mark.parametrize("name", ["ETH-PERP", "NDX-USD-PERP", "nas100-perp"])
def test_a_name_the_page_doesnt_show_finds_nothing(name: str) -> None:
    assert from_list(MARKET_LIST, name) is None


def _with(**changes: object) -> str:
    listed_now = json.loads(MARKET_LIST)
    listed_now["symbols"][1] |= changes
    return json.dumps(listed_now)


@pytest.mark.parametrize(
    "body",
    ["<html>", "[]", _with(tickSizes=[]), _with(tickSizes=[0.25]), _with(sizeDecimals="4"), _with(takerFee=None)],
    ids=["not json", "not an object", "no ticks", "a number tick", "text decimals", "no fee"],
)
def test_a_list_that_doesnt_read_is_never_guessed_at(body: str) -> None:
    with pytest.raises(UnexpectedShape):
        from_list(body, "NAS100-PERP")


def test_the_worst_loss_counts_the_markets_own_fee() -> None:
    nq = listed("NAS100-PERP")
    assert nq.trading is not None
    dearer = replace(nq, trading=replace(nq.trading, taker_fee=D("0.0001")))
    book = TopOfBook(nq.symbol, None, "27212.5", "1", "27213.5", "1")
    entry = Entry("buy", D("0.001"), D("27100"), None, None, "FOK")
    extra = worst_loss(entry, dearer, LIMITS, book) - worst_loss(entry, nq, LIMITS, book)
    assert extra == (D("27213.5") + D("27100")) * D("0.001") * (D("0.0001") - D("0.000025"))


class Chrome:
    """A tab's debugging session that plays back what the page sends while it reloads."""

    def __init__(self, events: list[dict[str, object]]) -> None:
        self.events = events
        self.sent: list[str] = []

    def send(self, method: str, params: dict[str, object] | None = None) -> int:
        self.sent.append(method)
        return len(self.sent)

    def recv(self) -> dict[str, object] | None:
        return self.events.pop(0) if self.events else None

    def close(self) -> None:
        pass


def _load(request: str, url: str) -> list[dict[str, object]]:
    return [
        {"method": "Network.requestWillBeSent", "params": {"requestId": request, "request": {"method": "GET", "url": url}}},
        {"method": "Network.loadingFinished", "params": {"requestId": request}},
    ]


def _page_loads_its_list(body: str) -> Chrome:
    # Page.enable, Network.enable and Page.reload are commands 1-3, so Chrome's answer to the
    # request for the list's body is 4.
    return Chrome([
        *_load("r1", f"{GATEWAY}/v3/exchangeInfo/leverageLimits"),
        *_load("r2", f"{GATEWAY}/v3/exchangeInfo"),
        {"id": 4, "result": {"body": body, "base64Encoded": False}},
    ])


def test_look_up_refreshes_the_tab_once_and_reads_the_market_from_the_page_s_own_list() -> None:
    chrome = _page_loads_its_list(MARKET_LIST)
    assert look_up(TAB, "BTC-PERP", connect=lambda _url: chrome) == listed("BTC-PERP")
    assert chrome.sent == ["Page.enable", "Network.enable", "Page.reload", "Network.getResponseBody"]


@pytest.mark.parametrize(
    ("chrome", "why"),
    [
        (_page_loads_its_list(MARKET_LIST), "Vest has no market ETH-PERP"),
        (_page_loads_its_list("<html>"), "Vest's market list doesn't read as expected"),
        (Chrome([{"method": "Inspector.detached"}]), r"couldn't read Vest's market list from the page \(lost the tab"),
        (Chrome([]), r"couldn't read Vest's market list from the page \(none within 0.2 s\)"),
    ],
    ids=["no such market", "unreadable list", "tab lost", "no list"],
)
def test_look_up_refuses_rather_than_guess(chrome: Chrome, why: str) -> None:
    with pytest.raises(Refused, match=why):
        look_up(TAB, "ETH-PERP", connect=lambda _url: chrome, wait_s=0.2)

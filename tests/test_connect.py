from __future__ import annotations

import importlib
from collections.abc import Callable
from typing import NoReturn

import pytest
from rig import LIMITS

from vestpy.cdp import Target
from vestpy.markets import NQ
from vestpy.trade import Refused, connect
from vestpy.trade.connect import find_tab
from vestpy.trade.events import Connected

CONNECT = importlib.import_module("vestpy.trade.connect")


def _tab(url: str) -> Target:
    return Target("id", url, "", "ws://127.0.0.1:9222/x")


NQ_TAB = _tab("https://next.vestmarkets.com/trade/NQ-PERP")


def test_the_one_nq_tab_is_found_among_others() -> None:
    others = [_tab("https://next.vestmarkets.com/portfolio"), _tab("https://example.com/trade/NQ-PERP"),
              _tab("https://next.vestmarkets.com.evil.example/trade/NQ-PERP"), _tab("https://next.vestmarkets.com/trade/GC-PERP")]
    assert find_tab([*others, NQ_TAB], NQ) is NQ_TAB


@pytest.mark.parametrize("tabs", [[], [NQ_TAB, NQ_TAB], [_tab("https://next.vestmarkets.com/trade/GC-PERP")]])
def test_no_tab_or_two_is_refused(tabs: list[Target]) -> None:
    with pytest.raises(Refused, match="expected one tab"):
        find_tab(tabs, NQ)


def test_the_computer_is_kept_awake_from_before_the_page_is_touched_until_connect_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    did: list[str] = []

    class Awake:
        holding = True

        def __init__(self, note: Callable[[str], None]) -> None:
            self.note = note

        def start(self) -> bool:
            did.append("hold")
            return True

        def stop(self) -> None:
            did.append("release")

    def one_tab(_port: int) -> list[Target]:
        return [NQ_TAB]

    def no_page(*_args: object) -> NoReturn:
        did.append("page")
        raise Refused("no page")

    monkeypatch.setattr(CONNECT, "list_targets", one_tab)
    monkeypatch.setattr(CONNECT, "open_form", no_page)
    monkeypatch.setattr(CONNECT, "KeepAwake", Awake)
    with pytest.raises(Refused, match="no page"), connect(LIMITS, on_event=lambda _event: None):
        pass
    assert did == ["hold", "page", "release"]


def test_connected_says_whether_the_computer_is_kept_awake() -> None:
    assert str(Connected("Account 02 Instant", True, True)) == "connected to Account 02 Instant (LIVE), keeping the computer awake"
    assert str(Connected("Account 02 Instant", False, False)) == "connected to Account 02 Instant (dry run); the computer may sleep"

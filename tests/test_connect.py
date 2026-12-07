from __future__ import annotations

import importlib
import os
from collections.abc import Callable
from typing import NoReturn

import pytest
from rig import LIMITS, NQ

from vestpy.cdp import Target
from vestpy.trade import Refused, connect
from vestpy.trade.connect import find_tab
from vestpy.trade.events import Connected
from vestpy.trade.tab_hold import TabHold, trader_on

CONNECT = importlib.import_module("vestpy.trade.connect")


def _tab(url: str) -> Target:
    return Target("id", url, "", "ws://127.0.0.1:9222/x")


NQ_TAB = _tab("https://next.vestmarkets.com/trade/NAS100-PERP")


def test_the_one_nq_tab_is_found_among_others() -> None:
    others = [_tab("https://next.vestmarkets.com/portfolio"), _tab("https://example.com/trade/NAS100-PERP"),
              _tab("https://next.vestmarkets.com.evil.example/trade/NAS100-PERP"), _tab("https://next.vestmarkets.com/trade/BTC-PERP"),
              _tab("https://next.vestmarkets.com/trade/NAS100-PERP-OLD")]
    assert find_tab([*others, NQ_TAB], "NAS100-PERP") is NQ_TAB


@pytest.mark.parametrize("tabs", [[], [NQ_TAB, NQ_TAB], [_tab("https://next.vestmarkets.com/trade/BTC-PERP")]])
def test_no_tab_or_two_is_refused(tabs: list[Target]) -> None:
    with pytest.raises(Refused, match="expected one tab on https://next.vestmarkets.com/trade/NAS100-PERP"):
        find_tab(tabs, "NAS100-PERP")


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

    def nq(_target: Target, name: str) -> object:
        did.append(f"look up {name}")
        return NQ

    def no_page(*_args: object) -> NoReturn:
        did.append("page")
        raise Refused("no page")

    monkeypatch.setattr(CONNECT, "list_targets", one_tab)
    monkeypatch.setattr(CONNECT, "open_form", no_page)
    monkeypatch.setattr(CONNECT, "KeepAwake", Awake)
    monkeypatch.setattr(CONNECT, "look_up", nq)
    with pytest.raises(Refused, match="no page"), connect(LIMITS, on_event=lambda _event: None):
        pass
    assert did == ["look up NAS100-PERP", "hold", "page", "release"]


def _one_tab(_port: int) -> list[Target]:
    return [NQ_TAB]


class _NoKeepAwake:
    holding = False

    def __init__(self, note: Callable[[str], None]) -> None: ...

    def start(self) -> bool:
        return False

    def stop(self) -> None: ...


def _no_page(*_args: object) -> NoReturn:
    raise Refused("no page")


def test_connect_holds_the_tab_from_before_it_refreshes_it_until_it_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    held: list[str | None] = []

    def nq(_target: Target, _name: str) -> object:
        held.append(trader_on(9222, "NAS100-PERP"))
        return NQ

    monkeypatch.setattr(CONNECT, "list_targets", _one_tab)
    monkeypatch.setattr(CONNECT, "look_up", nq)
    monkeypatch.setattr(CONNECT, "open_form", _no_page)
    monkeypatch.setattr(CONNECT, "KeepAwake", _NoKeepAwake)
    with pytest.raises(Refused, match="no page"), connect(LIMITS, on_event=lambda _event: None):
        pass
    assert held == [f"pid {os.getpid()}"]
    assert trader_on(9222, "NAS100-PERP") is None


def test_a_second_connect_is_refused_before_it_refreshes_a_held_tab(monkeypatch: pytest.MonkeyPatch) -> None:
    def refresh(_target: Target, _name: str) -> NoReturn:
        raise AssertionError("the tab was refreshed")

    monkeypatch.setattr(CONNECT, "list_targets", _one_tab)
    monkeypatch.setattr(CONNECT, "look_up", refresh)
    with TabHold(9222, "NAS100-PERP"):
        with pytest.raises(Refused, match=r"another trader \(pid \d+\) is connected to this tab"):
            with connect(LIMITS, on_event=lambda _event: None):
                pass
        assert trader_on(9222, "NAS100-PERP") is not None  # the refusal left the first one's hold


def test_connected_says_whether_the_computer_is_kept_awake() -> None:
    assert str(Connected("Account 02 Instant", True, True)) == "connected to Account 02 Instant (LIVE), keeping the computer awake"
    assert str(Connected("Account 02 Instant", False, False)) == "connected to Account 02 Instant (dry run); the computer may sleep"

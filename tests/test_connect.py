from __future__ import annotations

import pytest

from vestpy.cdp import Target
from vestpy.markets import NQ
from vestpy.trade import Refused
from vestpy.trade.connect import find_tab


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

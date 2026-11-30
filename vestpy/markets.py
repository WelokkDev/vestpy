"""The Vest markets that can be recorded, and what each one needs pinned.

Values are from Vest's exchangeInfo (`tickSizes[0]`), 2026-11-24.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Market:
    symbol: str
    book_step: str  # finest order-book price step: the page subscribes <symbol>@depth_<book_step>


MARKETS: dict[str, Market] = {
    m.symbol: m
    for m in (
        Market("NDX-USD-PERP", "0.25"),
        Market("GC-PERP", "0.1"),
    )
}


def require_known(symbols: set[str]) -> None:
    unknown = sorted(symbols - MARKETS.keys())
    if unknown:
        raise ValueError(f"no pinned market settings for {unknown}; add them to MARKETS in vestpy/markets.py")

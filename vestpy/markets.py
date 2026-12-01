"""The Vest markets this package knows, and what each one needs pinned.

Values are from Vest's exchangeInfo (`tickSizes[0]`), 2026-11-24, and its page, 2026-12-01.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class Trading:
    """What placing orders needs; markets without it can only be recorded."""

    pages: tuple[str, ...]
    size_unit: str  # as the order form names it
    size_step: Decimal


@dataclass(frozen=True, slots=True)
class Market:
    symbol: str
    book_step: str  # the price tick, and the finest order-book step: the page always subscribes it
    trading: Trading | None = None

    @property
    def book_channel(self) -> str:
        return f"{self.symbol}@depth_{self.book_step}"


NQ = Market("NDX-USD-PERP", "0.25", Trading(("/trade/NQ-PERP", "/trade/NDX-USD-PERP"), "NQ", Decimal("0.0001")))
GOLD = Market("GC-PERP", "0.1")
MARKETS: dict[str, Market] = {m.symbol: m for m in (NQ, GOLD)}


def require_known(symbols: set[str]) -> None:
    unknown = sorted(symbols - MARKETS.keys())
    if unknown:
        raise ValueError(f"no pinned market settings for {unknown}; add them to MARKETS in vestpy/markets.py")

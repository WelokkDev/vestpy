"""Vest's live prices from your open Vest tab, as events: tick by tick, or finished bars.

Off unless asked for, and nothing is written anywhere.

    from vestpy.prices import watch                 # prices only: no login, no orders
    with watch("5m", on_event=inbox.put):           # or "ticks", "1s", "1m", ...
        ...

    from vestpy.trade import connect                # or beside the trader
    with connect(limits, prices="5m", on_event=inbox.put) as trader:
        ...

    with connect(limits, prices="ticks", chart="1m", on_event=inbox.put) as trader:   # both
        ...

In the terminal: `python -m vestpy.prices --bars 5m`, or `--ticks`. Settings: `vestpy.prices.stream`.
After the page reconnects, missed chart candles come as `Filled`, and what can't be had as `Missing`.
"""

from vestpy.prices.events import Bar, Filled, History, Missing, Quote, TapePrint
from vestpy.prices.stream import CHART_INTERVALS, PriceStream, Setting, setting
from vestpy.prices.watch import Watching, watch

__all__ = [
    "CHART_INTERVALS", "Bar", "Filled", "History", "Missing", "PriceStream", "Quote", "Setting", "TapePrint", "Watching",
    "setting", "watch",
]

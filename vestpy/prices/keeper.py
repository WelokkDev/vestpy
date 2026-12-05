"""Keep the page's Trades tab showing: the page sends trades only while it does.

It shares the page's thread with the stop-trigger watch, so it waits on nothing, does nothing
while `may_click` says no, and looks at most every KEEP_EVERY_S.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from vestpy.prices.stream import PriceStream
from vestpy.trade.events import Event, Note

KEEP_EVERY_S = 5.0


class TradesTab:
    def __init__(
        self,
        stream: PriceStream,
        show_trades: Callable[[], bool],
        emit: Callable[[Event], None],
        *,
        may_click: Callable[[], bool] = lambda: True,
        every_s: float = KEEP_EVERY_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._stream = stream
        self._show = show_trades
        self._emit = emit
        self._may_click = may_click
        self._every_s = every_s
        self._clock = clock
        self._looked: float | None = None
        self._failing = False

    def keep(self) -> None:
        stream = self._stream
        if not stream.needs_trades or stream.trades_on() or stream.broken is not None or not self._may_click():
            return
        now = self._clock()
        if self._looked is not None and now - self._looked < self._every_s:
            return
        self._looked = now
        try:
            clicked = self._show()
        except Exception as e:
            if not self._failing:
                self._emit(Note(f"prices: couldn't show the Trades tab ({type(e).__name__}: {e}); trying again every {self._every_s:g} s"))
            self._failing = True
            return
        if self._failing or clicked:
            self._emit(Note("prices: clicked the Trades tab, so the page sends trades" if clicked else "prices: the Trades tab shows"))
        self._failing = False

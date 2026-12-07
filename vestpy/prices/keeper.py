"""What a price stream needs done on the page, from the page's thread between calls.

- `TradesTab`: keep the Trades tab showing, since the page sends trades only while it does. It
  shares the thread with the stop-trigger watch, so it waits on nothing, does nothing while
  `may_click` says no, and looks at most every KEEP_EVERY_S.
- `ChartRefresh`: refresh the tab once when chart candles were missed and the page hasn't loaded
  them again by itself, so the reloaded chart downloads them (`PriceStream.wants_refresh`).
  Never while the tab is `in_use`: then it tells the stream no refresh is coming.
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


class ChartRefresh:
    def __init__(
        self,
        stream: PriceStream,
        refresh: Callable[[], None],
        emit: Callable[[Event], None],
        *,
        may_refresh: Callable[[], bool] = lambda: True,
        in_use: Callable[[], bool] = lambda: False,
    ) -> None:
        """`may_refresh` says no for what clears by itself, and is asked again; `in_use` rules
        the refresh out for the candles held now."""
        self._stream = stream
        self._refresh = refresh
        self._emit = emit
        self._may_refresh = may_refresh
        self._in_use = in_use

    def keep(self) -> None:
        stream = self._stream
        if not stream.wants_refresh() or not self._may_refresh():
            return
        if self._in_use():
            stream.wont_refresh()
            return
        stream.refreshing()
        self._emit(Note("prices: refreshing the tab, so the chart loads the candles it missed while disconnected"))
        try:
            self._refresh()
        except Exception as e:
            self._emit(Note(f"prices: couldn't refresh the tab ({type(e).__name__}: {e}); check the page"))

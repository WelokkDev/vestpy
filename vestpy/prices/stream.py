"""One market's prices from the open Vest tab, as events.

- "ticks": every best bid/ask change (`Quote`) and every trade (`TapePrint`).
- A chart interval (1m ... 1d): Vest's own candles (`Bar`, source "chart"). The page's chart must
  show that interval. With history, the candles the chart loaded come first, as one `History`.
- Another interval that divides an hour (1s, 10s, 2m, ...): bars built from trades (source "prints").

`chart` adds the chart's candles beside ticks or bars built from trades, from the same messages.
Anything that goes wrong with those candles stops them alone (`chart_broken`), never the rest.

What goes unheard while the page reconnects is filled where Vest keeps it, and told where it
doesn't: chart candles from the chart's next candle download (`Filled`), trades and the bars
built from them as `Missing`. With `refreshes`, something refreshes the tab when the page
doesn't load the chart's candles again by itself (`wants_refresh`), or says it won't
(`wont_refresh`); see `vestpy.prices.bars`.

Trades come only while the page's Trades tab shows (`needs_trades`). Fed on the feed's thread;
`reasons()` and `wants_refresh()` take no lock. A message it can't read stops the stream, never the feed.
"""

from __future__ import annotations

import json
import re
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal
from urllib.parse import parse_qs, urlsplit

from vestpy.channels import Channels
from vestpy.fields import UnexpectedShape
from vestpy.markets import Market
from vestpy.messages import ExactPrint, TopOfBook, parse_exact_prints, parse_kline, parse_kline_rows
from vestpy.prices.bars import ChartBars, PrintBars
from vestpy.prices.events import History, Missing, Quote, TapePrint
from vestpy.trade.events import Event, Note
from vestpy.trade.health import Reason

CHART_INTERVALS: dict[str, int] = {
    "1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
    "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000, "6h": 21_600_000, "8h": 28_800_000,
    "12h": 43_200_000, "1d": 86_400_000,
}  # Vest's kline intervals, up to a day
UNIT_MS = {"s": 1000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}
KLINES_PATH = "/v2/klines"  # the chart's candle download
CHART_GRACE_S = 15.0  # on load the page subscribes 1m too, and drops it ~10 s later
REMEMBER_PRINTS = 10_000
REFRESH_AFTER_S = 5.0  # the page loads the chart's candles again by itself after some reconnects, within a second
FILL_WAIT_S = 60.0  # how long candles wait behind a hole with someone to refresh the tab
UNHEARD_TICKS = "trades weren't heard then, and Vest doesn't send them again"

type Kind = Literal["ticks", "chart", "prints"]


@dataclass(frozen=True, slots=True)
class Setting:
    kind: Kind
    interval: str | None = None  # "5m", "1s", ...; None for ticks
    interval_ms: int | None = None

    @property
    def needs_trades(self) -> bool:
        return self.kind != "chart"

    def __str__(self) -> str:
        if self.kind == "ticks":
            return "every bid/ask change and every trade"
        source = "Vest's chart" if self.kind == "chart" else "trades"
        return f"{self.interval} bars from {source}"


def setting(text: str) -> Setting:
    """'ticks', or an interval: '1s', '30s', '1m', '5m', '1h', ... ValueError for anything else."""
    if re.fullmatch(r"[1-9]\d*M", text.strip()):
        raise ValueError(f"{text.strip()!r} is a month in Vest's naming; for minutes write {text.strip().lower()!r}")
    t = text.strip().lower()
    if t == "ticks":
        return Setting("ticks")
    m = re.fullmatch(r"([1-9]\d*)([smhd])", t)
    if m is None:
        raise ValueError(f"prices must be 'ticks' or an interval such as '1s', '5m' or '1h', not {text!r}")
    ms = int(m.group(1)) * UNIT_MS[m.group(2)]
    for name, chart_ms in CHART_INTERVALS.items():
        if ms == chart_ms:
            return Setting("chart", name, ms)
    if 3_600_000 % ms:
        raise ValueError(
            f"{text!r} isn't on Vest's chart ({' '.join(CHART_INTERVALS)}), and bars built from trades"
            " must divide an hour (1s, 5s, 10s, 2m, ...)"
        )
    return Setting("prints", f"{ms // 60_000}m" if ms % 60_000 == 0 else f"{ms // 1000}s", ms)


def settings(prices: str | None, chart: str | None) -> tuple[Setting | None, Setting | None]:
    """`prices` and the chart interval beside it: a chart interval alone is `prices`. ValueError for
    a `chart` that isn't one of the chart's intervals, or that is beside one."""
    chosen = None if prices is None else setting(prices)
    extra = None if chart is None else setting(chart)
    if extra is not None and extra.kind != "chart":
        raise ValueError(f"chart must be one of the chart's intervals ({' '.join(CHART_INTERVALS)}), not {chart!r}")
    if chosen is None:
        return extra, None
    if extra is not None and chosen.kind == "chart":
        raise ValueError(f"prices is the chart's {chosen.interval} already: the page's chart shows one interval")
    return chosen, extra


class _Recent:
    def __init__(self, limit: int) -> None:
        self._order: deque[str] = deque()
        self._keys: set[str] = set()
        self._limit = limit

    def add(self, key: str) -> bool:
        """False if it was there already."""
        if key in self._keys:
            return False
        self._keys.add(key)
        self._order.append(key)
        if len(self._order) > self._limit:
            self._keys.discard(self._order.popleft())
        return True


class PriceStream:
    def __init__(
        self,
        chosen: Setting,
        market: Market,
        emit: Callable[[Event], None],
        *,
        history: bool = True,
        clock: Callable[[], float] = time.monotonic,
        refreshes: bool = False,
        chart: Setting | None = None,
    ) -> None:
        if chart is not None and (chart.kind != "chart" or chosen.kind == "chart"):
            raise ValueError("chart takes one of the chart's intervals, beside ticks or bars built from trades")
        self.setting = chosen
        self.chart = chart if chart is not None else chosen if chosen.kind == "chart" else None
        self._symbol = market.symbol
        self._emit = emit
        self._clock = clock
        self._trades_channel = f"{market.symbol}@trades_batch"
        self._chart_prefix = f"{market.symbol}@kline_"
        self._seen = _Recent(REMEMBER_PRINTS)
        self._quote: tuple[str, str, str, str] | None = None
        self._vest_ms: int | None = None
        self._trades: bool | None = None  # the page's trades channel: on, off, or never seen
        self.broken: str | None = None
        self.chart_broken: str | None = None  # the chart's candles beside the prices have stopped
        self._chart: ChartBars | None = None
        self._prints: PrintBars | None = None
        self._chart_channel: str | None = None
        self._chart_missing_since: float | None = None  # while the chart's candles aren't coming
        self._other_charts: tuple[str, ...] = ()  # the intervals the chart is sending instead
        self._chart_on = False
        self._chart_sockets: frozenset[str] = frozenset()
        self._trades_sockets: frozenset[str] = frozenset()
        self._held_since: float | None = None  # while chart candles wait behind a hole
        self.refreshes = refreshes  # something refreshes the tab when `wants_refresh` says so
        self.refreshed_at: float | None = None
        self._unrefreshed: float | None = None  # the `_held_since` no refresh will come for
        self._ticks_lost_from: int | None = None  # Vest's time when trades stopped, until they're back
        self.history_done = not history or self.chart is None
        if self.chart is not None and self.chart.interval is not None:
            self._chart = ChartBars(market.symbol, self.chart.interval, emit)
            self._chart_channel = f"{self._chart_prefix}{self.chart.interval}"
            self._chart_missing_since = clock()
        if chosen.kind == "prints" and chosen.interval is not None and chosen.interval_ms is not None:
            self._prints = PrintBars(market.symbol, chosen.interval, chosen.interval_ms, emit)

    @property
    def needs_trades(self) -> bool:
        return self.setting.needs_trades

    @property
    def _beside(self) -> bool:
        return self.chart is not None and self.chart is not self.setting

    def __str__(self) -> str:
        return f"{self.setting}, and {self.chart}" if self._beside else str(self.setting)

    def _chart_does(self, work: Callable[[], None], what: str) -> None:
        """Chart work: beside the prices, whatever goes wrong stops the chart's candles alone."""
        if not self._beside:
            work()
            return
        if self.chart_broken is not None:
            return
        try:
            work()
        except Exception as e:
            self.chart_broken = f"can't read {what} ({type(e).__name__}: {e}); the chart's candles have stopped"
            self._emit(Note(f"prices: {self.chart_broken}"))

    def trades_on(self) -> bool:
        """Takes no lock."""
        return self._trades is True

    # From the feed's thread

    def channels(self, channels: Channels) -> None:
        """A channel subscribed again on another socket while still on one counts as off and on again:
        the page reconnected before Chrome reported its old socket closed."""
        trades, sockets = channels.state(self._trades_channel), channels.sockets(self._trades_channel)
        again = trades is True and self._trades is True and not sockets <= self._trades_sockets
        self._trades_sockets = sockets
        if trades != self._trades or again:
            was, self._trades = self._trades, trades
            if was is True:
                self._trades_stopped()
            if trades is True and self._prints is not None:
                self._prints.start()
        if self._chart_channel is not None:
            on, sockets = channels.on(), channels.sockets(self._chart_channel)
            if self._chart_on and self._chart is not None and (not sockets or not sockets <= self._chart_sockets):
                self._chart.went_off()
            self._chart_sockets, self._chart_on = sockets, bool(sockets)
            if sockets:
                self._chart_missing_since = None
            elif self._chart_missing_since is None:
                self._chart_missing_since = self._clock()
            self._other_charts = tuple(sorted(c.removeprefix(self._chart_prefix) for c in on if c.startswith(self._chart_prefix) and c != self._chart_channel))

    def _trades_stopped(self) -> None:
        if self._prints is not None:
            self._prints.stop()
        if self.setting.kind == "ticks" and self._ticks_lost_from is None:
            self._ticks_lost_from = self._vest_ms

    def book(self, top: TopOfBook, chrome_ms: int | None = None) -> None:
        if self.broken is not None:
            return
        if top.ts_ms is not None:
            self._advance(top.ts_ms)
        if self.setting.kind != "ticks":
            return
        key = (top.bid, top.bid_qty, top.ask, top.ask_qty)
        if key == self._quote:
            return
        self._quote = key
        self._emit(Quote(
            self._symbol, Decimal(top.bid), Decimal(top.bid_qty), Decimal(top.ask), Decimal(top.ask_qty), top.ts_ms, chrome_ms
        ))

    def frame(self, channel: str, msg: Mapping[str, object]) -> None:
        if self.broken is not None:
            return
        try:
            ts = msg.get("tsMs")
            ts = ts if isinstance(ts, int) and not isinstance(ts, bool) else None
            if channel == self._trades_channel:
                if not self.needs_trades:
                    return  # unused: an unreadable one mustn't stop chart candles
                prints = parse_exact_prints(msg)
                self._heard_prints(prints)
                # tsMs is a watermark: no trade has come stamped before an earlier batch's tsMs
                stamps = [*([] if ts is None else [ts]), *(p.time_ms for p in prints)]
                if self._prints is not None and stamps:
                    self._prints.clock(max(stamps), trades=True)
                return
            if ts is not None:
                self._advance(ts)
            interval_ms = None if self.chart is None else self.chart.interval_ms
            if channel == self._chart_channel and (chart := self._chart) is not None and interval_ms is not None:
                self._chart_does(lambda: chart.update(parse_kline(msg, interval_ms)), f"a {channel} message")
                self._note_holding()
        except UnexpectedShape as e:
            self.broken = f"can't read a {channel} message ({e}); the price stream has stopped"
            self._emit(Note(f"prices: {self.broken}"))

    def _advance(self, vest_ms: int) -> None:
        if self._vest_ms is None or vest_ms > self._vest_ms:
            self._vest_ms = vest_ms
            if self._prints is not None:
                self._prints.clock(vest_ms)

    def _heard_prints(self, prints: list[ExactPrint]) -> None:
        for p in prints:
            if not self._seen.add(p.print_id):
                continue
            if self.setting.kind == "ticks":
                lost = self._ticks_lost_from
                if lost is not None and self._trades is True and p.time_ms > lost:
                    self._ticks_lost_from = None
                    self._emit(Missing(self._symbol, "ticks", lost, p.time_ms, UNHEARD_TICKS))
                self._emit(TapePrint(self._symbol, p.print_id, p.time_ms, p.price, p.qty, p.side))
            elif self._prints is not None:
                self._prints.add(p)

    def wants_candles(self, url: str) -> bool:
        """The chart's candle download for this market and interval, when it would be read: the
        first, for the History, and any while chart candles may have been missed."""
        chart, interval = self._chart, None if self.chart is None else self.chart.interval
        if chart is None or interval is None or self.chart_broken is not None:
            return False
        if self.history_done and not chart.wants_candles():
            return False
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        return (
            parts.path == KLINES_PATH
            and query.get("symbol") == [self._symbol]
            and query.get("interval") == [interval]
        )

    def candles(self, body: str | None, failed: str | None = None) -> None:
        """The chart's candle download, or why it couldn't be read: the first is the History, and
        any of them fills candles the chart's channel missed (`ChartBars.fill`)."""
        chart, interval_ms = self._chart, None if self.chart is None else self.chart.interval_ms
        if chart is None or self.chart is None or interval_ms is None or self.chart_broken is not None:
            return
        first = not self.history_done
        if not first and not chart.wants_candles():
            return
        self.history_done = True
        try:
            if body is None:
                raise UnexpectedShape(failed or "no body")
            candles, roll = parse_kline_rows(json.loads(body, parse_float=Decimal), interval_ms)
        except (UnexpectedShape, ValueError) as e:
            what = "no history" if first else "missed candles not filled"
            self._emit(Note(f"prices: {what}, couldn't read the chart's candles ({e})"))
            return
        interval = self.chart.interval or ""

        def take() -> None:
            if first:
                self._emit(History(self._symbol, interval, chart.history(candles, roll)))
            chart.fill(candles, roll)

        self._chart_does(take, "the chart's candles")
        self._note_holding()

    def _note_holding(self) -> None:
        if self._chart is None or not self._chart.holding:
            self._held_since = None
        elif self._held_since is None:
            self._held_since = self._clock()

    def tick(self) -> None:
        """On the feed's thread, often: candles held too long for a fill go out without it."""
        since, chart = self._held_since, self._chart
        if since is None or chart is None or self.broken is not None or self.chart_broken is not None:
            return
        wait_s = FILL_WAIT_S if self.refreshes and since != self._unrefreshed else REFRESH_AFTER_S
        if self._clock() - since >= wait_s:
            why = f"the chart's channel was off then, and its candles weren't loaded again within {wait_s:.0f} s"
            self._chart_does(lambda: chart.give_up(why), "the chart's held candles")
            self._note_holding()

    # From any thread

    def wants_refresh(self) -> bool:
        """Chart candles have waited REFRESH_AFTER_S behind a hole the page hasn't filled by itself:
        a refresh makes the chart load its candles again. Once per hole. Takes no lock."""
        since, refreshed = self._held_since, self.refreshed_at
        return (
            self.refreshes and since is not None and self.broken is None and self.chart_broken is None
            and since != self._unrefreshed and (refreshed is None or refreshed < since)
            and self._clock() - since >= REFRESH_AFTER_S
        )

    def refreshing(self) -> None:
        self.refreshed_at = self._clock()

    def wont_refresh(self) -> None:
        """No refresh will come for the candles held now: `tick` sends them without waiting
        FILL_WAIT_S for one. Takes no lock."""
        self._unrefreshed = self._held_since

    def reasons(self) -> list[Reason]:
        """Worst first; empty when the stream can deliver. Takes no lock."""
        found: list[Reason] = []
        if (broken := self.broken) is not None:
            found.append(Reason("prices_broken", broken))
        if self.needs_trades and self._trades is False:
            found.append(Reason("trades_off", "the page isn't sending trades (its Trades tab isn't showing)"))
        elif self.needs_trades and self._trades is None:
            found.append(Reason("no_trades", "no trades heard yet (is the page's Trades tab showing?)"))
        interval = None if self.chart is None else self.chart.interval
        if (chart_broken := self.chart_broken) is not None:
            found.append(Reason("chart_broken", chart_broken))
            return found
        if self._held_since is not None:
            found.append(Reason("filling", f"{interval} candles were missed while the chart's channel"
                                " was off; the ones after wait for the chart to load them again"))
        since, others = self._chart_missing_since, self._other_charts
        if since is not None:
            if others and self._clock() - since >= CHART_GRACE_S:
                found.append(Reason(
                    "chart_interval",
                    f"the chart shows {', '.join(others)}, not {interval}: set it to {interval} on the page",
                ))
            else:
                found.append(Reason("no_chart", f"no {interval} candles from the chart"))
        return found

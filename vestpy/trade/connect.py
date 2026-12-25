"""Connect a Trader to the Vest tab open in Vest Chrome."""

from __future__ import annotations

import threading
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager

from vestpy.awake import KeepAwake
from vestpy.cdp import DEBUG_PORT, list_targets
from vestpy.trade.events import Connected, Emitter, Event, Note, PageStep
from vestpy.trade.feed import LiveFeed
from vestpy.trade.form import OrderForm
from vestpy.trade.health_watch import HealthWatch
from vestpy.trade.page import PageLink, find_tab, look_up, open_form
from vestpy.trade.page_thread import PageThread
from vestpy.trade.rules import Limits, Refused
from vestpy.trade.tab_finder import TabFinder
from vestpy.trade.tab_hold import TabHold
from vestpy.trade.trader import Trader

__all__ = ["connect", "find_tab", "look_up"]

READY_S = 30.0
HISTORY_WAIT_S = 10.0
RESYNC_WAIT_S = 30.0
TEARDOWN_S = 10.0  # each step of leaving; a stuck page call must not keep the process alive


def bounded(step: Callable[[], object], seconds: float) -> str | None:
    """Run `step` on a thread of its own: why it failed, or that it was still running after
    `seconds` (it is left behind, a daemon), or None."""
    failed: list[str] = []

    def run() -> None:
        try:
            step()
        except Exception as e:
            failed.append(f"{type(e).__name__}: {e}")

    thread = threading.Thread(target=run, name="vestpy-teardown", daemon=True)
    thread.start()
    thread.join(seconds)
    if thread.is_alive():
        return f"still busy after {seconds:g} s"
    return failed[0] if failed else None


def _then(first: Callable[[], None], second: Callable[[], None]) -> Callable[[], None]:
    def both() -> None:
        first()
        second()

    return both


def _refresh(form: OrderForm, feed: LiveFeed) -> None:
    """Refresh the tab, then wait for the feed to check the account on the page's new socket, so
    the trader's next call finds it settled rather than reconnecting."""
    checked = feed.resyncs
    form.reload()
    feed.wait_for(lambda: True if feed.resyncs > checked or feed.pending is not None else None, RESYNC_WAIT_S)


def _in_use(trader: Trader, feed: LiveFeed) -> bool:
    """The trader needs the tab as it is: a refresh would drop the account socket and hold up a
    close for as long as it takes."""
    return (
        trader.working is not None
        or trader.halted is not None
        or feed.look(lambda: bool(feed.state.open_positions() or feed.state.open_orders()))
    )


def _may_show_trades(trader: Trader, feed: LiveFeed) -> bool:
    """Not while an entry works (the click shares the page's thread with the trigger watch), nor
    while the page reconnects: it may not show the tab then, and subscribes trades again once back."""
    return not feed.book_off and not feed.reconnecting and trader.working is None


@contextmanager
def connect(
    limits: Limits,
    *,
    live: bool = False,
    market: str = "NAS100-PERP",
    port: int = DEBUG_PORT,
    on_event: Callable[[Event], None] | None = None,
    prices: str | None = None,
    chart: str | None = None,
    timing: bool = False,
) -> Generator[Trader]:
    """Attach to your own logged-in tab on `market`, named as the page shows it, and refresh it
    twice: once to read the market's details from the list the page downloads (`look_up`),
    once to see the account socket open. Anyone else's refresh could land in the middle of its
    clicks, so for as long as it is connected it holds the tab (`vestpy.trade.tab_hold`): a
    price watch or a second `connect` on that tab refuses.

    `on_event` hears every event, on vestpy's threads: see `vestpy.trade.events`. That
    includes HealthChanged, from a watch on `trader.health()`: see `vestpy.trade.health_watch`.
    Leaving drops a stop entry that is still waiting, and closes nothing.

    If the tab closes, crashes or leaves Vest, or Chrome restarts, the trader waits for the
    market's tab, opening it if nobody has (`vestpy.trade.tab_finder`), then checks the account as
    after any reconnect. Until then every call that needs the page is refused.

    While connected it keeps the computer from idle-sleeping on macOS or Windows
    (`vestpy.awake`), and `Connected` says whether it could.

    `prices` turns on a price stream: "ticks", or bars such as "1s" or "5m" (see
    `vestpy.prices`). For a chart interval it waits up to HISTORY_WAIT_S for the History, and
    when the page reconnects without loading the chart's candles again, it refreshes the tab
    once, with the account checked, so the candles missed are filled. Never with an entry
    working, a position or order open, or the trader halted: those candles come as `Missing`.
    `chart`, a chart interval, adds the chart's candles beside "ticks" or bars built from trades,
    with their History waited for the same way, but it never refreshes the tab: candles the
    page doesn't load again by itself come as `Missing`.
    Without `on_event`, ticks aren't printed: printing runs on the thread that keeps the bid/ask.
    `timing` tells a `CallTimed` for every trader call and a `PageStep` for every job on the
    page's thread and every slow idle step.
    """
    # Imported here: vestpy.prices imports vestpy.trade.
    from vestpy.prices.keeper import ChartRefresh, TradesTab
    from vestpy.prices.stream import PriceStream, settings

    chosen, extra = settings(prices, chart)  # fails before anything is touched
    from vestpy.prices.events import print_but_ticks

    emit = Emitter(print_but_ticks if on_event is None else on_event)
    target = find_tab(list_targets(port), market)
    with TabHold(port, market):
        traded = look_up(target, market)
        page_thread = PageThread()
        if timing:
            page_thread.on_step = lambda doing, queued, started, ended: emit(PageStep(doing, queued, started, ended))
        stream = None if chosen is None else PriceStream(chosen, traded, emit, refreshes=chosen.kind == "chart", chart=extra)
        feed = LiveFeed(target, traded, emit=emit, on_change=page_thread.wake, prices=stream, reattach=True)
        cleanup = ExitStack()
        awake = KeepAwake(lambda words: emit(Note(words)))
        page_thread.start()
        try:
            awake.start()
            link = PageLink(port, cleanup)
            form = page_thread.run(lambda: open_form(link, target.url))
            feed.start()
            if feed.wait_for(lambda: feed.problem() is None or None, READY_S) is None:
                raise Refused(f"the page isn't ready: {feed.problem()}")
            page_thread.run(form.wait_loaded)
            trader = Trader(form, feed, limits, traded, page_thread=page_thread, live=live, emit=emit, timing=timing)
            if stream is not None:
                emit(Note(f"prices: {stream}"))
            if stream is not None and feed.wait_for(lambda: stream.history_done or None, HISTORY_WAIT_S) is None:
                interval = None if stream.chart is None else stream.chart.interval
                emit(Note(
                    f"prices: no {interval} history yet: the page loads the chart's own interval (often 1m too),"
                    f" and the chart isn't on {interval}. Set it, and the history follows."
                ))
            if stream is not None and stream.needs_trades:
                keeper = TradesTab(stream, form.show_trades, emit, may_click=lambda: _may_show_trades(trader, feed))
                page_thread.run(keeper.keep, doing="showing the Trades tab")
                page_thread.idle = _then(page_thread.idle, keeper.keep)
                page_thread.idle_doing = "the working entry, or the Trades tab"
            if stream is not None and stream.refreshes:
                refresher = ChartRefresh(
                    stream, lambda: _refresh(form, feed), emit,
                    may_refresh=lambda: feed.problem() is None, in_use=lambda: _in_use(trader, feed),
                )
                page_thread.idle = _then(page_thread.idle, refresher.keep)
                page_thread.idle_doing = "the working entry, or refreshing the tab for missed candles"
            finder = TabFinder(feed, form, link, emit, port=port, market=market, account=limits.account)
            page_thread.idle = _then(page_thread.idle, finder.keep)
            emit(Connected(page_thread.run(form.account), live, awake.holding))
            watch = HealthWatch(trader.health, emit)
            watch.start()
            try:
                yield trader
            finally:
                watch.stop()  # leaving on purpose isn't news
                if (problem := bounded(trader.leave, TEARDOWN_S)) is not None:
                    emit(Note(f"leaving didn't work ({problem}); check the form on the page"))
        finally:
            page_thread.idle = lambda: None
            try:
                if (problem := bounded(lambda: page_thread.run(cleanup.close), TEARDOWN_S)) is not None:
                    emit(Note(f"couldn't close the link to the page ({problem}); leaving it"))
            finally:
                try:
                    page_thread.stop(TEARDOWN_S)
                    feed.stop()
                    if feed.ident is not None:
                        feed.join(5)
                finally:
                    awake.stop()

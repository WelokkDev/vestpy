"""A runnable bracket bot: vestpy's bars in, VestBroker's orders out.

It is a wiring example, not a strategy: the signal only exists to exercise the order path
(a waiting entry, its cancel, a fill, Vest's stop and target, the exits).

    uv run python examples/bracket_bot.py                 # signals only: no login, nothing sent
    uv run python examples/bracket_bot.py --account "Account 02 Instant" \\
        --size 0.0001 --max-loss 0.50 --max-leverage 10   # dry run: fills the form, never sends it
    ... --live                                            # real orders

Each finished bar arms a buy stop one tick above its high, with the stop loss one tick below
its low and the target --rr times that distance above the trigger. An entry that hasn't
triggered by the next bar is cancelled, and the bar after arms a new one. It stops arming
after --max-trades round trips. Ctrl+C cancels a waiting entry and closes an open trade.
"""

from __future__ import annotations

import argparse
import queue
import sys
import time
from collections.abc import Callable
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from urllib.error import URLError

from vest_broker import Bracket, BrokerEvent, VestBroker

from vestpy.cdp import DEBUG_PORT
from vestpy.prices import Bar, watch
from vestpy.session import log, now_ms
from vestpy.trade import Limits, Refused, Trader, connect
from vestpy.trade.events import Event

LATE_MS = 5000  # bars held back while the page reconnected come late, in order: too old to act on
SETTLE_S = 10.0


def levels(bar: Bar, tick: Decimal, rr: Decimal) -> tuple[Decimal, Decimal, Decimal]:
    """The buy stop's trigger, its stop loss and its target, on the tick: a chart bar's own
    prices needn't be."""
    trigger = (bar.high / tick).to_integral_value(ROUND_CEILING) * tick + tick
    stop = (bar.low / tick).to_integral_value(ROUND_FLOOR) * tick - tick
    target = ((trigger + (trigger - stop) * rr) / tick).to_integral_value(ROUND_HALF_UP) * tick
    return trigger, stop, target


class BreakoutBot:
    def __init__(
        self, broker: VestBroker | None, *, tick: Decimal, size: Decimal | None, rr: Decimal, max_trades: int
    ) -> None:
        self._broker = broker  # None: signals only
        self._tick = tick
        self._size = size
        self._rr = rr
        self._max_trades = max_trades
        self.active: int | None = None  # the bracket's id
        self._filled = False
        self._cancel_sent = False
        self.trades = 0

    def on_bar(self, bar: Bar) -> None:
        self.handle_events()
        log(str(bar))
        if self.active is not None:
            if not self._filled and not self._cancel_sent:
                log(f"entry #{self.active} not triggered: cancelling")
                assert self._broker is not None
                self._broker.cancel(self.active)
                self._cancel_sent = True
            return
        if self.trades >= self._max_trades:
            return
        if now_ms() - bar.end_ms > LATE_MS:
            log("that bar came late: not acting on it")
            return
        trigger, stop, target = levels(bar, self._tick, self._rr)
        if self._broker is None or self._size is None:
            log(f"[signal] would arm a buy stop at {trigger}, stop {stop}, target {target}")
            return
        self.active = self._broker.submit(
            Bracket("long", self._size, stop, target, "stop", trigger, tag=f"breakout of the {bar.interval} bar")
        )
        self._filled = self._cancel_sent = False
        log(f"entry #{self.active}: buy stop at {trigger}, stop {stop}, target {target}")

    def handle_events(self) -> None:
        if self._broker is None:
            return
        for event in self._broker.drain():
            self._log_event(event)
            if event.bracket_id != self.active:
                continue
            if event.kind == "entry_fill":
                self._filled = True
            elif event.kind in ("stop_fill", "target_fill", "flatten_fill"):
                self.trades += 1
                self.active = None
            elif event.kind == "cancelled":
                self.active = None

    def shutdown(self) -> None:
        """Cancel a waiting entry, or close the open trade, and wait for the broker to say so."""
        bracket_id = self.active
        if self._broker is None or bracket_id is None:
            return
        if self._filled:
            log("closing the open trade")
            self._broker.flatten()
        else:
            log(f"cancelling entry #{bracket_id}")
            self._broker.cancel(bracket_id)
        until = time.monotonic() + SETTLE_S
        while not self._idle() and time.monotonic() < until:
            time.sleep(0.25)
            self.handle_events()
        if not self._idle():
            log(f"WARNING bracket #{bracket_id} didn't settle: check the page")

    def _idle(self) -> bool:
        return self.active is None

    def left_behind(self) -> str | None:
        """What stopping without `shutdown()` leaves, in words."""
        if self.active is None:
            return None
        if self._filled:
            return f"bracket #{self.active} is open on Vest, with its stop and target: check the page"
        return f"entry #{self.active} was waiting, and is dropped on leaving"

    @staticmethod
    def _log_event(event: BrokerEvent) -> None:
        detail = {
            "entry_fill": f"filled {event.size} at {event.price}",
            "protection_placed": f"Vest holds its stop at {event.stop_price} and target at {event.target_price}",
            "stop_fill": f"stopped out at {event.price}",
            "target_fill": f"target hit at {event.price}",
            "flatten_fill": event.reason or f"closed at {event.price}",
            "cancelled": f"cancelled ({event.reason})",
        }[event.kind]
        log(f"#{event.bracket_id} {detail}")


def run(bot: BreakoutBot, inbox: queue.Queue[Event], ended: Callable[[], str | None]) -> int:
    """Bars to the bot, everything else to the terminal, until Ctrl+C or `ended` says why."""
    try:
        while (why := ended()) is None:
            try:
                event = inbox.get(timeout=0.5)
            except queue.Empty:
                bot.handle_events()
                continue
            if isinstance(event, Bar):
                bot.on_bar(event)
            else:
                log(str(event))
                bot.handle_events()
    except KeyboardInterrupt:
        log("stopping")
        bot.shutdown()
        return 0
    log(f"stopped: {why}")
    if (left := bot.left_behind()) is not None:
        log(left)
    return 1


def _broken(trader: Trader) -> str | None:
    """Why the trader can't go on, or None. A lost tab isn't the end: it carries on once the tab is back."""
    final = [r.words for r in trader.health().reasons if r.state == "broken" and r.code != "tab_gone"]
    return "; ".join(final) or None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--market", default="NAS100-PERP", help="as the page names it (default NAS100-PERP)")
    parser.add_argument("--bars", default="1m", metavar="INTERVAL", help="the chart's own (it must show it), or built from trades, such as 10s")
    parser.add_argument("--account", help='the full name on the page, like "Account 02 Instant"; without it, signals only')
    parser.add_argument("--size", type=Decimal, help="in the market's units; also the most vestpy will send")
    parser.add_argument("--max-loss", type=Decimal, help="dollars an entry may lose at its stop, fees included")
    parser.add_argument("--max-leverage", type=int)
    parser.add_argument("--live", action="store_true", help="send real orders (default with --account: a dry run)")
    parser.add_argument("--rr", type=Decimal, default=Decimal(2), help="the target, as a multiple of the risk")
    parser.add_argument("--max-trades", type=int, default=1)
    parser.add_argument("--port", type=int, default=DEBUG_PORT, help="Vest Chrome's debugging port")
    args = parser.parse_args(argv)
    limits = (args.size, args.max_loss, args.max_leverage)
    if args.account is None and (args.live or any(v is not None for v in limits)):
        parser.error("--live, --size, --max-loss and --max-leverage need --account")
    if args.account is not None and any(v is None for v in limits):
        parser.error("--account needs --size, --max-loss and --max-leverage: every limit is a decision")

    inbox: queue.Queue[Event] = queue.Queue()
    try:
        if args.account is None:
            with watch(args.bars, market=args.market, port=args.port, on_event=inbox.put) as watching:
                tick = Decimal(watching.market.book_step)
                log(f"signals only on {args.market} {args.bars}: nothing is sent (add --account for a dry run)")
                bot = BreakoutBot(None, tick=tick, size=None, rr=args.rr, max_trades=args.max_trades)
                return run(bot, inbox, watching.ended)

        broker = VestBroker(on_status=log)

        def listener(event: Event) -> None:
            broker.on_event(event)
            inbox.put(event)

        allowed = Limits(args.account, args.size, args.max_loss, args.max_leverage)
        with connect(
            allowed, live=args.live, market=args.market, port=args.port, prices=args.bars, on_event=listener
        ) as trader:
            broker.start(trader)
            try:
                log("LIVE: real orders will be sent" if args.live else "dry run: the form is filled and checked, never sent")
                tick = Decimal(trader.instrument.book_step)
                bot = BreakoutBot(broker, tick=tick, size=args.size, rr=args.rr, max_trades=args.max_trades)
                return run(bot, inbox, lambda: _broken(trader))
            finally:
                broker.close()
    except KeyboardInterrupt:
        return 0
    except URLError as e:
        print(f"bracket_bot: can't reach Vest Chrome on port {args.port} ({e.reason}); start it first", file=sys.stderr)
    except ImportError as e:
        print(f"bracket_bot: {e}; placing orders needs Playwright (uv sync --extra trade)", file=sys.stderr)
    except (Refused, ValueError) as e:
        print(f"bracket_bot: {e}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())

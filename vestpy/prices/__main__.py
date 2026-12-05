"""Watch NQ's prices in the terminal, from the Vest tab open in Vest Chrome. For debugging.

    uv run python -m vestpy.prices --ticks       # every bid/ask change and every trade
    uv run python -m vestpy.prices --bars 5m     # Vest's chart candles: the chart must show 5m
    uv run python -m vestpy.prices --bars 1m --history   # first the 1m candles the chart loads (reloads the tab)
    uv run python -m vestpy.prices --bars 1s     # built from trades

Needs no login, places no orders, writes nothing. --history reloads the tab, which breaks a
trader connected to it.
"""

from __future__ import annotations

import argparse
import sys
import time
from urllib.error import URLError

from vestpy.cdp import DEBUG_PORT
from vestpy.prices.stream import CHART_INTERVALS
from vestpy.prices.watch import watch
from vestpy.session import log
from vestpy.trade.rules import Refused


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m vestpy.prices",
        description="Watch NQ's live prices from the open Vest tab. Writes nothing.",
    )
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--ticks", action="store_true", help="every bid/ask change and every trade (clicks the Trades tab)")
    which.add_argument(
        "--bars", metavar="INTERVAL",
        help=f"finished bars: the chart's own for {' '.join(CHART_INTERVALS)} (the chart must show it);"
        " built from trades for others that divide an hour, such as 1s or 10s (clicks the Trades tab)",
    )
    parser.add_argument(
        "--history", action="store_true",
        help="for chart candles: reload the tab once, to start with the candles the chart loads."
        " Breaks a trader connected to the same tab",
    )
    parser.add_argument("--port", type=int, default=DEBUG_PORT, help="Vest Chrome's debugging port")
    args = parser.parse_args(argv)
    try:
        with watch("ticks" if args.ticks else args.bars, history=args.history, port=args.port) as watching:
            while (why := watching.ended()) is None:
                time.sleep(0.5)
            log(f"stopped: {why}")
            return 1
    except KeyboardInterrupt:
        return 0
    except URLError as e:
        print(f"vestpy.prices: can't reach Vest Chrome on port {args.port} ({e.reason}); start it first", file=sys.stderr)
    except (Refused, ValueError) as e:
        print(f"vestpy.prices: {e}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())

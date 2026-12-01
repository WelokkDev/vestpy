"""python -m vestpy.record: record Vest prices by listening to your own open Chrome.

Writes one raw drop file per run (vestpy.record.drop). Records until Ctrl-C, for
--minutes N, or through a daily window (--start 18:00 --end 16:00, ET). From
Python, call `record`. Start the Vest Chrome app first.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import cast

from vestpy.cdp import DEBUG_PORT
from vestpy.markets import NQ, require_known
from vestpy.paths import data_path
from vestpy.record.lock import AlreadyRecording
from vestpy.record.tap import record
from vestpy.session import ET, log, window


def _clock_time(text: str) -> dtime:
    return datetime.strptime(text, "%H:%M").time()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m vestpy.record", description=__doc__)
    p.add_argument("--symbols", default=NQ.symbol, help="comma-separated Vest symbols")
    p.add_argument("--start", type=_clock_time, metavar="HH:MM", help="daily window start, ET (with --end)")
    p.add_argument("--end", type=_clock_time, metavar="HH:MM", help="daily window end, ET; at or before --start means the next day")
    p.add_argument("--minutes", type=float, help="record for N minutes from now")
    p.add_argument("--port", type=int, default=DEBUG_PORT)
    p.add_argument("--root", type=Path, default=None, help="recordings folder (default: the data path)")
    args = p.parse_args(argv)
    if (args.start is None) != (args.end is None):
        p.error("--start and --end go together")
    if args.start is not None and args.minutes is not None:
        p.error("use --minutes or --start/--end, not both")
    symbols = [s.strip() for s in str(args.symbols).split(",") if s.strip()]
    try:
        require_known(set(symbols))
    except ValueError as e:
        log(f"STOPPED: {e}")
        return 2
    root = cast(Path | None, args.root) or data_path()
    now = datetime.now(ET)
    start: datetime | None = None
    until: datetime | None = None
    if args.minutes is not None:
        until = now + timedelta(minutes=float(args.minutes))
    elif args.start is not None:
        today = window(now, cast(dtime, args.start), cast(dtime, args.end))
        if today is None:
            log(f"today's {args.start:%H:%M}-{args.end:%H:%M} ET window is over")
            return 0
        start, until = today
    try:
        done = record(symbols, root, start=start, until=until, port=int(args.port))
    except AlreadyRecording as e:
        log(f"STOPPED: {e}")
        return 2
    return 130 if done.reason == "interrupted" else 0


if __name__ == "__main__":
    sys.exit(main())

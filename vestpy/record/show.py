"""python -m vestpy.record.show [--day YYYY-MM-DD]: what a day's recordings hold."""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime
from pathlib import Path

from vestpy.paths import data_path
from vestpy.record.drop import drop_dir, print_summary, summarize
from vestpy.session import ET


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m vestpy.record.show", description=__doc__)
    p.add_argument("--day", help="YYYY-MM-DD (ET); default today")
    p.add_argument("--root", type=Path, default=None, help="recordings folder (default: the data path)")
    args = p.parse_args(argv)
    day = date.fromisoformat(args.day) if args.day else datetime.now(ET).date()
    folder = drop_dir(args.root or data_path(), day)
    files = sorted(folder.glob("tap-*.jsonl.gz")) if folder.exists() else []
    if not files:
        print(f"no drop files for {day} in {folder}")
        return 0
    for f in files:
        print_summary(summarize(f))
    return 0


if __name__ == "__main__":
    sys.exit(main())

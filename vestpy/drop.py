"""Raw drop files: what the tap writes during a session.

One gzip JSON-lines file per tap run, under <root>/drop/<YYYY-MM-DD ET>/. Kept
frames are stored exactly as received, best bid/ask lines carry Vest's decimal
text, and coverage edges are lines too, so a file describes itself. It is
flushed every 5 s, so a crash loses at most 5 s, and `read_drop` accepts a
truncated tail.

    python -m vestpy.drop [--day YYYY-MM-DD]   # what a day's drop files hold
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import time
import zlib
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import cast

from vestpy.messages import TopOfBook
from vestpy.paths import data_path
from vestpy.session import ET

VERSION = "tap.v1"
FLUSH_EVERY_S = 5.0


def drop_dir(root: Path, day: date) -> Path:
    return root / "drop" / day.isoformat()


class DropCorrupt(Exception):
    pass


class DropWriter:
    def __init__(
        self, root: Path, symbols: list[str], *, now_ms: int, clock: Callable[[], float] = time.time
    ) -> None:
        start = datetime.fromtimestamp(now_ms / 1000, ET)
        self.path = drop_dir(root, start.date()) / f"tap-{start:%H%M%S}-{os.getpid()}.jsonl.gz"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._file = open(self.path, "xb")
        self._gz = gzip.GzipFile(fileobj=self._file, mode="wb", compresslevel=6, mtime=0)
        self._clock = clock
        self._last_flush = clock()
        self.lines: Counter[str] = Counter()
        self._write({"k": "start", "r": now_ms, "v": VERSION, "symbols": symbols, "pid": os.getpid()})

    def _write(self, obj: dict[str, object]) -> None:
        self._gz.write((json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n").encode())
        self.lines[str(obj["k"])] += 1
        self.maybe_flush()

    def frame(self, raw: str, recv_ms: int) -> None:
        self._write({"k": "frame", "r": recv_ms, "p": raw})

    def bbo(self, top: TopOfBook, recv_ms: int, book: str | None) -> None:
        self._write(
            {
                "k": "bbo", "r": recv_ms, "s": top.symbol, "t": top.ts_ms,
                "b": top.bid, "bq": top.bid_qty, "a": top.ask, "aq": top.ask_qty, "book": book,
            }
        )

    def cover(self, symbol: str, is_open: bool, at_ms: int, reason: str) -> None:
        self._write({"k": "cover", "r": at_ms, "s": symbol, "open": is_open, "reason": reason})

    def maybe_flush(self) -> None:
        if self._clock() - self._last_flush >= FLUSH_EVERY_S:
            self.flush()

    def flush(self) -> None:
        self._gz.flush()
        self._last_flush = self._clock()

    def close(self, at_ms: int, reason: str) -> None:
        self._write({"k": "end", "r": at_ms, "reason": reason})
        self._gz.close()
        self._file.close()


def read_drop(path: Path) -> tuple[list[dict[str, object]], bool]:
    """Every readable line, and whether the file's end was damaged (a crash).

    Decompresses in small chunks and, at the first bad byte, keeps everything
    decoded before it, so a cut-off file or zeros or junk at its end lose only
    the damaged tail, never the whole file. After damage, reading stops at the
    first line that isn't valid JSON.
    """
    out, damaged = _inflate(path.read_bytes())
    parts = out.decode("utf-8", errors="replace" if damaged else "strict").split("\n")
    if parts.pop():
        damaged = True
    lines: list[dict[str, object]] = []
    for i, part in enumerate(parts):
        try:
            obj: object = json.loads(part)
        except json.JSONDecodeError as e:
            if damaged:
                break
            raise DropCorrupt(f"{path.name} line {i + 1} is not JSON") from e
        if not isinstance(obj, dict):
            if damaged:
                break
            raise DropCorrupt(f"{path.name} line {i + 1} is not an object")
        lines.append(cast(dict[str, object], obj))
    return lines, damaged


def _inflate(data: bytes, chunk: int = 4096) -> tuple[bytes, bool]:
    out = bytearray()
    pos = 0
    while pos < len(data):
        d = zlib.decompressobj(wbits=31)
        while pos < len(data) and not d.eof:
            piece = data[pos:pos + chunk]
            before = d.copy()
            try:
                out += d.decompress(piece)
            except zlib.error:
                d = before
                for k in range(len(piece)):
                    try:
                        out += d.decompress(piece[k:k + 1])
                    except zlib.error:
                        break
                return bytes(out), True
            pos += len(piece) - len(d.unused_data) if d.eof else len(piece)
        if not d.eof:
            return bytes(out), True
    return bytes(out), False


@dataclass
class SymbolSummary:
    prints: int = 0
    tickers: int = 0
    bbo: int = 0
    coverage: list[tuple[int, int | None, str]] = field(default_factory=lambda: list[tuple[int, int | None, str]]())


@dataclass
class DropSummary:
    path: Path
    size: int
    truncated: bool
    kinds: Counter[str] = field(default_factory=lambda: Counter[str]())
    symbols: dict[str, SymbolSummary] = field(default_factory=lambda: dict[str, SymbolSummary]())
    first_ms: int | None = None
    last_ms: int | None = None


def summarize(path: Path) -> DropSummary:
    """What a drop file holds, per symbol; prints are counted once by Vest's print id."""
    lines, truncated = read_drop(path)
    s = DropSummary(path, path.stat().st_size, truncated)
    print_ids: dict[str, set[str]] = {}
    opened: dict[str, tuple[int, str]] = {}
    for line in lines:
        kind = str(line.get("k"))
        s.kinds[kind] += 1
        r = line.get("r")
        if isinstance(r, int):
            s.first_ms = r if s.first_ms is None else s.first_ms
            s.last_ms = r
        if kind == "frame":
            _count_frame(s, print_ids, line.get("p"))
        elif kind == "bbo":
            s.symbols.setdefault(str(line.get("s")), SymbolSummary()).bbo += 1
        elif kind == "cover" and isinstance(r, int):
            sym = str(line.get("s"))
            if line.get("open") is True:
                opened[sym] = (r, str(line.get("reason", "")))
            elif sym in opened:
                start, _ = opened.pop(sym)
                s.symbols.setdefault(sym, SymbolSummary()).coverage.append((start, r, str(line.get("reason", ""))))
    for sym, (start, _) in opened.items():
        ended = "file ended while covering" if truncated else "no closing line"
        s.symbols.setdefault(sym, SymbolSummary()).coverage.append((start, None, ended))
    return s


def _count_frame(s: DropSummary, print_ids: dict[str, set[str]], payload: object) -> None:
    if not isinstance(payload, str):
        return
    msg: object = json.loads(payload)
    if not isinstance(msg, dict):
        return
    m = cast(dict[str, object], msg)
    symbol, _, kind = str(m.get("channel", "")).partition("@")
    entry = s.symbols.setdefault(symbol, SymbolSummary())
    if kind == "ticker":
        entry.tickers += 1
    elif kind == "trades_batch":
        data = m.get("data")
        seen = print_ids.setdefault(symbol, set())
        for item in cast(list[object], data) if isinstance(data, list) else []:
            pid = cast(dict[str, object], item).get("id") if isinstance(item, dict) else None
            if isinstance(pid, str) and pid not in seen:
                seen.add(pid)
                entry.prints += 1


def _clock_str(ms: int | None) -> str:
    return "-" if ms is None else f"{datetime.fromtimestamp(ms / 1000, ET):%H:%M:%S}"


def print_summary(s: DropSummary) -> None:
    flag = "  DAMAGED END (crash?): read up to the damage" if s.truncated else ""
    print(f"{s.path.name}  {s.size / 1024:,.0f} KB  {_clock_str(s.first_ms)}-{_clock_str(s.last_ms)} ET{flag}")
    for sym, e in sorted(s.symbols.items()):
        print(f"  {sym:14} {e.prints:>8,} prints  {e.tickers:>7,} ticker  {e.bbo:>8,} bid/ask changes")
        for opened, closed, reason in e.coverage:
            span = "" if closed is None else f" ({(closed - opened) / 60000:.1f} min)"
            print(f"    covered {_clock_str(opened)}-{_clock_str(closed)}{span}: ended by {reason}")
        if not e.coverage:
            print("    never covered (no finest-step book received for it)")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m vestpy.drop", description=__doc__)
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

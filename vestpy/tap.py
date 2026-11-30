"""python -m vestpy.tap: record Vest prices by listening to your own open Chrome.

Reads the websocket frames the Vest page already receives, through Chrome's
local debugging port. It sends nothing to Vest. The one exception: if the tab
shows no frames 10 s after attaching (Chrome only reports connections opened
while listening), it refreshes that tab once, like pressing Cmd-R.

Writes one raw drop file per run (vestpy.drop). Records until Ctrl-C, for
--minutes N, or through a daily window (--start 18:00 --end 16:00, ET). From
Python, call `record`. Start the Vest Chrome app first.
"""

from __future__ import annotations

import argparse
import os
import queue
import sys
import threading
import time
import urllib.error
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import NamedTuple, Protocol, cast

from vestpy.cdp import DEBUG_PORT, CdpSession, Target, connect_session, list_targets
from vestpy.drop import DropWriter, print_summary, summarize
from vestpy.markets import require_known
from vestpy.messages import ORIGIN
from vestpy.paths import data_path
from vestpy.router import BOOK_STEP, FrameRouter
from vestpy.session import ET, log, sleep_until, window

DEFAULT_SYMBOLS = ("NDX-USD-PERP",)
RELOAD_AFTER_S = 10.0
DISCOVER_EVERY_S = 10.0
STALE_S = 60.0


class TapEvent(NamedTuple):
    kind: str
    target_id: str
    recv_ms: int
    data: str


def _now_ms() -> int:
    return int(time.time() * 1000)


class Listener(Protocol):
    def start(self) -> None: ...
    def stop(self) -> None: ...


class TabListener(threading.Thread):
    def __init__(
        self,
        target: Target,
        out: queue.Queue[TapEvent],
        *,
        connect: Callable[[str], CdpSession] = connect_session,
        clock: Callable[[], float] = time.time,
        reload_after_s: float = RELOAD_AFTER_S,
    ) -> None:
        super().__init__(daemon=True, name=f"vest-tab-{target.id[:8]}")
        self.target = target
        self._out = out
        self._connect = connect
        self._clock = clock
        self._reload_after_s = reload_after_s
        self._stopping = threading.Event()

    def stop(self) -> None:
        self._stopping.set()

    def _emit(self, kind: str, data: str = "") -> None:
        self._out.put(TapEvent(kind, self.target.id, _now_ms(), data))

    def run(self) -> None:
        try:
            session = self._connect(self.target.ws_url)
        except Exception as e:
            self._emit("detached", f"could not attach: {e}")
            return
        reason = "stopped"
        try:
            session.send("Network.enable")
            session.send("Page.enable")
            self._emit("attached", self.target.url)
            attached_at = self._clock()
            seen_frame = reloaded = False
            while not self._stopping.is_set():
                msg = session.recv()
                if msg is None:
                    if not seen_frame and not reloaded and self._clock() - attached_at >= self._reload_after_s:
                        session.send("Page.reload")
                        reloaded = True
                        self._emit("reloaded", "no frames since attaching; refreshed the Vest tab once")
                    continue
                method = msg.get("method")
                params = msg.get("params")
                p = cast(dict[str, object], params) if isinstance(params, dict) else {}
                if method == "Network.webSocketFrameReceived":
                    response = p.get("response")
                    r = cast(dict[str, object], response) if isinstance(response, dict) else {}
                    payload = r.get("payloadData")
                    if r.get("opcode") == 1 and isinstance(payload, str):
                        seen_frame = True
                        self._emit("frame", payload)
                elif method == "Network.webSocketClosed":
                    self._emit("socket_closed")
                elif method == "Page.frameNavigated":
                    frame = p.get("frame")
                    f = cast(dict[str, object], frame) if isinstance(frame, dict) else {}
                    if "parentId" not in f:
                        self._emit("navigated", str(f.get("url", "")))
                elif method in ("Inspector.detached", "Inspector.targetCrashed"):
                    reason = str(method)
                    break
        except Exception as e:
            reason = f"{type(e).__name__}: {e}"
        finally:
            try:
                session.close()
            except Exception:
                pass
            self._emit("detached", reason)


@dataclass
class TapResult:
    coverage_sessions: int = 0
    stop_reason: str = ""


@dataclass
class _Covering:
    opened_ms: int
    last_data: float
    last_ms: int
    tabs: set[str] = field(default_factory=lambda: set[str]())


ListenerFactory = Callable[[Target, "queue.Queue[TapEvent]"], Listener]


def _default_listener(target: Target, out: queue.Queue[TapEvent]) -> Listener:
    return TabListener(target, out)


class Tap:
    """Listens to every Vest tab and keeps coverage per symbol.

    A symbol is covered while some tab delivers its finest-step book (the
    bid/ask record is live). Coverage closes when the last such tab detaches,
    after 60 s without that book, or when the run ends, and is stamped at the
    last such book message received, never at the moment the silence was noticed.
    """

    def __init__(
        self,
        drop: DropWriter,
        symbols: list[str],
        *,
        until_s: float,
        port: int = DEBUG_PORT,
        targets: Callable[[int], list[Target]] = list_targets,
        listener: ListenerFactory = _default_listener,
        clock: Callable[[], float] = time.time,
        log: Callable[[str], None] = print,
    ) -> None:
        self._drop = drop
        self._symbols = symbols
        self._until = until_s
        self._port = port
        self._targets = targets
        self._listener = listener
        self._clock = clock
        self._log = log
        self.router = FrameRouter(drop, set(symbols), log, on_data=self._receiving)
        self.result = TapResult()
        self._queue: queue.Queue[TapEvent] = queue.Queue()
        self._listeners: dict[str, Listener] = {}
        self._covering: dict[str, _Covering] = {}
        self._ever_covered: set[str] = set()
        self._current_tab = ""
        self._started = clock()
        self._warned: set[str] = set()
        self.coverage: list[tuple[str, int, int, str]] = []

    def run(self) -> TapResult:
        last_discover = float("-inf")
        reason = "error"
        try:
            while self._clock() < self._until:
                now = self._clock()
                if now - last_discover >= DISCOVER_EVERY_S:
                    last_discover = now
                    self._discover()
                    self._warn_missing()
                try:
                    event = self._queue.get(timeout=0.5)
                except queue.Empty:
                    event = None
                if event is not None:
                    self._on_event(event)
                for symbol, c in list(self._covering.items()):
                    if self._clock() - c.last_data > STALE_S:
                        self._close(symbol, f"stale: no {BOOK_STEP[symbol]}-step book for {STALE_S:.0f}s")
                self._drop.maybe_flush()
            reason = "window_end"
        except KeyboardInterrupt:
            reason = "interrupted"
            raise
        finally:
            for listener in self._listeners.values():
                listener.stop()
            for symbol in list(self._covering):
                self._close(symbol, reason)
            self._drop.flush()
            self.result.stop_reason = reason
        return self.result

    def _discover(self) -> None:
        try:
            targets = self._targets(self._port)
        except (urllib.error.URLError, OSError):
            self._warn_once("no-chrome", "Chrome's debugging port isn't open; start the Vest Chrome app")
            return
        self._warned.discard("no-chrome")
        vest = [t for t in targets if t.url.startswith(ORIGIN)]
        if not vest and not self._listeners:
            self._warn_once("no-tab", "no Vest tab is open in the Vest Chrome window")
        for t in vest:
            if t.id not in self._listeners:
                self._warned.discard("no-tab")
                listener = self._listener(t, self._queue)
                self._listeners[t.id] = listener
                listener.start()

    def _warn_missing(self) -> None:
        if self._clock() - self._started < 30:
            return
        for symbol in self._symbols:
            if symbol not in self._ever_covered:
                self._warn_once(
                    f"missing-{symbol}",
                    f"no {BOOK_STEP[symbol]}-step book for {symbol} yet; is a tab open on it? "
                    "(if one is, Vest may have changed that market's price step)",
                )

    def _on_event(self, e: TapEvent) -> None:
        if e.kind == "frame":
            self._current_tab = e.target_id
            self.router.handle(e.data, e.recv_ms)
        elif e.kind == "attached":
            self._log(f"listening to tab {e.data}")
        elif e.kind == "reloaded":
            self._log(e.data)
        elif e.kind == "navigated" and not e.data.startswith(ORIGIN):
            self._log(f"a Vest tab navigated away ({e.data})")
        elif e.kind == "socket_closed":
            self._log("a page's connection closed (the page reconnects by itself)")
        elif e.kind == "detached":
            self._listeners.pop(e.target_id, None)
            self._log(f"stopped listening to a tab ({e.data})")
            for symbol, c in list(self._covering.items()):
                c.tabs.discard(e.target_id)
                if not c.tabs:
                    self._close(symbol, f"tab detached: {e.data}")

    def _receiving(self, symbol: str, recv_ms: int) -> None:
        c = self._covering.get(symbol)
        if c is None:
            self._drop.cover(symbol, True, recv_ms, "receiving")
            c = self._covering[symbol] = _Covering(recv_ms, self._clock(), recv_ms)
            self._ever_covered.add(symbol)
            self.result.coverage_sessions += 1
            self._log(f"receiving {symbol}")
        c.last_data = self._clock()
        c.last_ms = max(c.last_ms, recv_ms)
        c.tabs.add(self._current_tab)

    def _close(self, symbol: str, reason: str) -> None:
        c = self._covering.pop(symbol, None)
        if c is None:
            return
        closed_ms = c.last_ms
        self._drop.cover(symbol, False, closed_ms, reason)
        self.coverage.append((symbol, c.opened_ms, closed_ms, reason))
        if reason != "window_end":
            self._log(f"not receiving {symbol}: {reason}")

    def _warn_once(self, key: str, text: str) -> None:
        if key not in self._warned:
            self._warned.add(key)
            self._log(text)


class AlreadyRecording(Exception):
    pass


class RecorderLock:
    """One recorder per drop root: a second one hears the same tabs and records everything twice.

    The lock file holds the recorder's pid. A lock whose pid is no longer running
    (a crash, kill -9) is taken over.
    """

    def __init__(self, root: Path) -> None:
        self.path = root / "drop" / ".tap.lock"

    def __enter__(self) -> RecorderLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        mine = self.path.with_name(f".tap.lock.{os.getpid()}")
        mine.write_text(str(os.getpid()))
        try:
            for _ in range(2):
                try:
                    os.link(mine, self.path)
                    return self
                except FileExistsError:
                    pid = _lock_pid(self.path)
                    if pid is not None and _running(pid):
                        raise AlreadyRecording(
                            f"another recorder (pid {pid}) is already running; stop it first, "
                            f"or delete {self.path} if no recorder is running"
                        ) from None
                    self.path.unlink(missing_ok=True)
            raise AlreadyRecording(f"could not take {self.path}; is another recorder starting?")
        finally:
            mine.unlink(missing_ok=True)

    def __exit__(self, *_exc: object) -> None:
        if _lock_pid(self.path) == os.getpid():
            self.path.unlink(missing_ok=True)


def _lock_pid(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def _running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@dataclass(frozen=True, slots=True)
class Recording:
    path: Path
    reason: str


def record(
    symbols: list[str],
    root: Path,
    *,
    start: datetime | None = None,
    until: datetime | None = None,
    port: int = DEBUG_PORT,
) -> Recording:
    """Record `symbols` to one drop file under `root`, from `start` (default now) to
    `until` (default Ctrl-C). Holds the recorder lock throughout, the wait included.
    """
    require_known(set(symbols))
    with RecorderLock(root):
        if start is not None and datetime.now(ET) < start:
            log(f"waiting for the window to open at {start.astimezone(ET):%H:%M} ET")
            sleep_until(start)
        drop = DropWriter(root, symbols, now_ms=int(time.time() * 1000))
        until_s = float("inf") if until is None else until.timestamp()
        tap = Tap(drop, symbols, until_s=until_s, port=port, log=log)
        ends = "Ctrl-C" if until is None else f"{until.astimezone(ET):%H:%M} ET"
        log(f"listening through Chrome (port {port}) for {', '.join(symbols)} until {ends}")
        log(f"raw file: {drop.path}")
        reason = "error"
        try:
            tap.run()
            reason = "window_end"
        except KeyboardInterrupt:
            log("interrupted; everything received so far is saved")
            reason = "interrupted"
        finally:
            drop.close(int(time.time() * 1000), reason)
            c = tap.router.counts
            log(
                f"done: {c.prints:,} prints, {c.ticks:,} ticker, {c.bbo:,} best bid/ask changes; "
                f"{c.duplicates:,} duplicate frames skipped; {c.private:,} private, "
                f"{c.other_book_steps:,} coarser-book and "
                f"{c.other_markets:,} other-market frames dropped; {c.anomalies} unreadable (kept raw)"
            )
            print_summary(summarize(drop.path))
        return Recording(drop.path, reason)


def _clock_time(text: str) -> dtime:
    return datetime.strptime(text, "%H:%M").time()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m vestpy.tap", description=__doc__)
    p.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS), help="comma-separated Vest symbols")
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

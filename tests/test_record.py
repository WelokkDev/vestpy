from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
from collections.abc import Mapping
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import cast

import pytest

import vestpy.record.__main__ as cli
import vestpy.record.lock as lock_module
import vestpy.record.tap as tap_module
from vestpy.cdp import ORIGIN, Target
from vestpy.fields import UnexpectedShape
from vestpy.messages import parse_depth, parse_prints, parse_ticker
from vestpy.record.__main__ import main
from vestpy.record.drop import DropWriter, read_drop, summarize
from vestpy.record.lock import (
    AlreadyRecording,
    RecorderLock,
    _running_windows,  # pyright: ignore[reportPrivateUsage]
)
from vestpy.record.router import FrameRouter
from vestpy.record.tap import Listener, TabListener, Tap, TapEvent, record
from vestpy.session import ET, window

NQ = "NDX-USD-PERP"
T0 = 1_795_573_857_000
PRINTS_MSG = {
    "channel": f"{NQ}@trades_batch",
    "data": [
        {
            "id": "96faf31aedc84711b2da3a4f43d95c20:116143019:0",
            "price": "26013.5",
            "qty": "0.253",
            "quoteQty": "6581.4155",
            "side": "sell",
            "time": 1795573857633,
        }
    ],
    "tsMs": 1795573857633,
}
TICKER_MSG = {
    "channel": f"{NQ}@ticker",
    "data": {
        "symbol": NQ,
        "oneHrFundingRate": "-0.0000040750402698735",
        "cumFunding": "547.97",
        "imbalance": "0.0000",
        "indexPrice": "26023.25",
        "markPrice": "26013.5",
        "marginMarkPrice": "25723.25",
        "priceChange": "-187.75",
        "priceChangePercent": "-0.71",
        "status": "TRADING",
        "capitalStatus": "TRADING",
    },
    "tsMs": 1795573858046,
}
DEPTH_MSG = {
    "channel": f"{NQ}@depth_0.25",
    "data": {
        "bids": [["26013.50", "0"], ["26013.25", "2.4286"], ["26013.00", "4.8573"]],
        "asks": [["26016.25", "2.4286"], ["26016.75", "4.8573"]],
    },
    "tsMs": 1795573858000,
}
COARSE_DEPTH_MSG = {
    **DEPTH_MSG,
    "channel": f"{NQ}@depth_2.5",
    "data": {"bids": [["26012.5", "50"]], "asks": [["26017.5", "60"]]},
}
PAGE = Target("tab1", "https://next.vestmarkets.com/trade/NQ-PERP", "Vest", "ws://127.0.0.1:9222/devtools/page/tab1")


def _writer(tmp_path: Path) -> DropWriter:
    return DropWriter(tmp_path, [NQ], now_ms=T0, clock=lambda: 0.0)


def _kinds(path: Path) -> list[str]:
    return [str(line["k"]) for line in read_drop(path)[0]]


def test_parse_real_messages() -> None:
    [p] = parse_prints(NQ, PRINTS_MSG)
    assert (p.print_id[:8], p.price, p.qty, p.side, p.time_ms) == ("96faf31a", 26013.5, 0.253, "sell", 1795573857633)
    tick = parse_ticker(NQ, TICKER_MSG)
    assert (tick.mark, tick.index, tick.margin_mark, tick.status) == (26013.5, 26023.25, 25723.25, "TRADING")
    top = parse_depth(NQ, DEPTH_MSG)
    assert top is not None and (top.bid, top.bid_qty, top.ask, top.ask_qty) == ("26013.25", "2.4286", "26016.25", "2.4286")


def test_parse_rejects_changed_shapes() -> None:
    with pytest.raises(UnexpectedShape):
        parse_prints(NQ, {"data": [{"price": "1"}]})
    with pytest.raises(UnexpectedShape):
        parse_ticker("GC-PERP", TICKER_MSG)
    with pytest.raises(UnexpectedShape):
        parse_depth(NQ, {"data": {"bids": [[26013.25, 1.0]], "asks": []}})


def _et(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=ET)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (_et(25, 8), (_et(25, 9, 25), _et(25, 15, 35))),
        (_et(25, 12), (_et(25, 9, 25), _et(25, 15, 35))),
        (_et(25, 15, 35), None),
    ],
)
def test_a_daytime_window(now: datetime, expected: tuple[datetime, datetime] | None) -> None:
    assert window(now, dtime(9, 25), dtime(15, 35)) == expected


@pytest.mark.parametrize(
    ("now", "opens"),
    [(_et(25, 2), _et(24, 18)), (_et(25, 17), _et(25, 18)), (_et(25, 23), _et(25, 18))],
)
def test_an_overnight_window_ends_the_next_day(now: datetime, opens: datetime) -> None:
    assert window(now, dtime(18), dtime(16)) == (opens, opens + timedelta(hours=22))


def test_the_window_reads_now_in_eastern_time() -> None:
    utc = datetime.fromisoformat("2026-11-25T17:00:00+00:00")
    assert window(utc, dtime(9, 25), dtime(15, 35)) == (_et(25, 9, 25), _et(25, 15, 35))


def test_drop_file_round_trips_frames_verbatim(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    raw = json.dumps(PRINTS_MSG)
    w.frame(raw, T0 + 1)
    w.close(T0 + 2, "window_end")
    assert w.path.parent == tmp_path / "drop" / "2026-11-24"
    lines, truncated = read_drop(w.path)
    assert not truncated
    assert [line["k"] for line in lines] == ["start", "frame", "end"]
    assert lines[1]["p"] == raw


def test_drop_file_survives_a_crash_up_to_the_last_flush(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    w.frame(json.dumps(PRINTS_MSG), T0 + 1)
    w.flush()
    w.frame(json.dumps(TICKER_MSG), T0 + 2)
    crashed = tmp_path / "crashed.jsonl.gz"
    crashed.write_bytes(w.path.read_bytes())
    lines, truncated = read_drop(crashed)
    assert truncated
    assert [line["k"] for line in lines] == ["start", "frame"]
    s = summarize(crashed)
    assert (s.truncated, s.symbols[NQ].prints) == (True, 1)


def test_router_keeps_nq_prints_and_ticker_verbatim_and_drops_the_rest(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    r = FrameRouter(w, {NQ}, log=lambda _t: None)
    assert r.handle(json.dumps(PRINTS_MSG), 1) == NQ
    assert r.handle(json.dumps(TICKER_MSG), 2) == NQ
    assert r.handle(json.dumps({**TICKER_MSG, "channel": "GC-PERP@ticker"}), 3) is None
    assert r.handle(json.dumps({"channel": "positions", "data": [{"size": "1"}]}), 4) is None
    assert r.handle(json.dumps({"data": "pong"}), 5) is None
    w.close(6, "window_end")
    c = r.counts
    assert (c.prints, c.ticks, c.other_markets, c.private, c.ignored) == (1, 1, 1, 1, 1)
    assert _kinds(w.path) == ["start", "frame", "frame", "end"]


def test_bbo_lines_keep_decimal_text_from_the_finest_book_on_change_only(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    r = FrameRouter(w, {NQ}, log=lambda _t: None)
    r.handle(json.dumps(DEPTH_MSG), 1)
    r.handle(json.dumps(COARSE_DEPTH_MSG), 2)
    r.handle(json.dumps(DEPTH_MSG), 3)
    w.close(4, "window_end")
    bbo = [line for line in read_drop(w.path)[0] if line["k"] == "bbo"]
    assert len(bbo) == 1
    assert {k: bbo[0][k] for k in ("s", "t", "b", "bq", "a", "aq", "book")} == {
        "s": NQ, "t": 1795573858000, "b": "26013.25", "bq": "2.4286", "a": "26016.25", "aq": "2.4286", "book": "0.25",
    }


def test_unreadable_frames_are_kept_raw_and_never_stop_the_recording(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    covered: list[str] = []
    r = FrameRouter(w, {NQ}, log=lambda _t: None, on_data=lambda s, _ms: covered.append(s))
    bad_prints = json.dumps({"channel": f"{NQ}@trades_batch", "data": [{"price": "x"}]})
    bad_book = json.dumps({"channel": f"{NQ}@depth_0.25", "data": {"bids": "?", "asks": []}})
    for i in range(200):
        r.handle(bad_prints, i)
        r.handle(bad_book, i)
    r.handle(json.dumps(PRINTS_MSG), 999)
    w.close(1000, "window_end")
    assert r.counts.anomalies == 400 and r.counts.prints == 1
    assert covered == []
    assert _kinds(w.path).count("frame") == 401


@pytest.mark.parametrize("tail", [b"", b"\0" * 4096, bytes(range(256)) * 16])
def test_a_damaged_end_loses_only_the_damage(tmp_path: Path, tail: bytes) -> None:
    w = _writer(tmp_path)
    for i in range(200):
        w.frame(json.dumps({**TICKER_MSG, "tsMs": i}), i)
    w.flush()
    damaged = tmp_path / "damaged.jsonl.gz"
    damaged.write_bytes(w.path.read_bytes() + tail)
    lines, is_damaged = read_drop(damaged)
    assert is_damaged
    assert len(lines) == 201


def test_junk_after_a_cleanly_closed_file_keeps_every_line(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    w.frame(json.dumps(PRINTS_MSG), 1)
    w.close(2, "window_end")
    damaged = tmp_path / "junk.jsonl.gz"
    damaged.write_bytes(w.path.read_bytes() + b"\0" * 512)
    lines, is_damaged = read_drop(damaged)
    assert is_damaged and [line["k"] for line in lines] == ["start", "frame", "end"]


class FakeSession:
    def __init__(self, events: list[dict[str, object]]) -> None:
        self.events = events
        self.sent: list[str] = []
        self.idle = 0

    def send(self, method: str, params: dict[str, object] | None = None) -> int:
        self.sent.append(method)
        return len(self.sent)

    def recv(self) -> dict[str, object] | None:
        if self.events:
            return self.events.pop(0)
        self.idle += 1
        return {"method": "Inspector.detached"} if self.idle > 3 else None

    def close(self) -> None:
        pass


def _frame(msg: object) -> dict[str, object]:
    return {"method": "Network.webSocketFrameReceived", "params": {"response": {"opcode": 1, "payloadData": json.dumps(msg)}}}


def _drain(q: queue.Queue[TapEvent]) -> list[TapEvent]:
    out: list[TapEvent] = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


def test_listener_reports_frames_and_never_reloads_when_frames_flow() -> None:
    session = FakeSession([_frame(PRINTS_MSG), {"method": "Network.webSocketClosed", "params": {}}])
    q: queue.Queue[TapEvent] = queue.Queue()
    clock = [0.0]

    def tick() -> float:
        clock[0] += 5.0
        return clock[0]

    TabListener(PAGE, q, connect=lambda _u: session, clock=tick).run()
    assert [e.kind for e in _drain(q)] == ["attached", "frame", "socket_closed", "detached"]
    assert session.sent == ["Page.enable", "Network.enable"]


def test_listener_refreshes_a_silent_tab_exactly_once() -> None:
    session = FakeSession([])
    q: queue.Queue[TapEvent] = queue.Queue()
    clock = [0.0]

    def tick() -> float:
        clock[0] += 5.0
        return clock[0]

    TabListener(PAGE, q, connect=lambda _u: session, clock=tick, reload_after_s=10.0).run()
    assert session.sent.count("Page.reload") == 1
    assert [e.kind for e in _drain(q)] == ["attached", "reloaded", "detached"]


def _navigated(url: str, **frame: str) -> dict[str, object]:
    return {"method": "Page.frameNavigated", "params": {"frame": {"id": "f1", "url": url, **frame}}}


@pytest.mark.parametrize(
    "url",
    ["https://search.example/?q=private+words", "https://next.vestmarkets.com.evil.example/", "about:blank", ""],
)
def test_the_listener_stops_when_the_tab_leaves_vest_and_never_says_where_to(url: str) -> None:
    session = FakeSession([_frame(PRINTS_MSG), _navigated(url), _frame(TICKER_MSG)])
    q: queue.Queue[TapEvent] = queue.Queue()
    TabListener(PAGE, q, connect=lambda _u: session).run()
    events = _drain(q)
    assert [e.kind for e in events] == ["attached", "frame", "detached"]
    assert events[-1].data == "the tab left Vest"


def test_the_listener_keeps_going_within_vest_and_when_only_a_frame_inside_moves() -> None:
    session = FakeSession(
        [_navigated(f"{ORIGIN}/portfolio"), _navigated("https://chart.example/", parentId="top"), _frame(PRINTS_MSG)]
    )
    q: queue.Queue[TapEvent] = queue.Queue()
    TabListener(PAGE, q, connect=lambda _u: session).run()
    assert [e.kind for e in _drain(q)] == ["attached", "frame", "detached"]


def test_what_follows_the_question_mark_in_a_tabs_address_is_never_reported() -> None:
    q: queue.Queue[TapEvent] = queue.Queue()
    page = Target("t", f"{ORIGIN}/trade/NQ-PERP?code=secret", "", "ws://x")
    TabListener(page, q, connect=lambda _u: FakeSession([])).run()
    assert _drain(q)[0].data == f"{ORIGIN}/trade/NQ-PERP"


def test_a_tab_that_comes_back_to_vest_is_listened_to_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tap_module, "DISCOVER_EVERY_S", 1.0)
    started: list[str] = []

    class Leaves:
        def __init__(self, target: Target, out: queue.Queue[TapEvent]) -> None:
            self.target, self.out = target, out

        def start(self) -> None:
            started.append(self.target.id)
            self.out.put(TapEvent("detached", self.target.id, 1, "the tab left Vest"))

        def stop(self) -> None:
            pass

    clock = [0.0]

    def now() -> float:
        clock[0] += 0.5
        return clock[0]

    w = DropWriter(tmp_path, [NQ], now_ms=T0, clock=now)
    away = Target(PAGE.id, "https://search.example/", "", "ws://x")
    seen = iter([[PAGE], [away], [away], [PAGE]])
    Tap(w, [NQ], until_s=12.0, targets=lambda _p: next(seen, [away]), listener=Leaves, clock=now, log=lambda _t: None).run()
    assert started == [PAGE.id, PAGE.id]


class FakeListener:
    def __init__(self, target: Target, out: queue.Queue[TapEvent], events: list[TapEvent]) -> None:
        self.target, self.out, self.events = target, out, events

    def start(self) -> None:
        for e in self.events:
            self.out.put(e)

    def stop(self) -> None:
        pass


def test_tap_writes_coverage_edges_into_the_drop_file(tmp_path: Path) -> None:
    events = [
        TapEvent("attached", "tab1", 0, PAGE.url),
        TapEvent("frame", "tab1", 1000, json.dumps(PRINTS_MSG)),
        TapEvent("frame", "tab1", 1100, json.dumps(DEPTH_MSG)),
        TapEvent("detached", "tab1", 1200, "Inspector.detached"),
    ]
    clock = [0.0]

    def now() -> float:
        clock[0] += 0.25
        return clock[0]

    def factory(t: Target, q: queue.Queue[TapEvent]) -> Listener:
        return FakeListener(t, q, events)

    w = DropWriter(tmp_path, [NQ], now_ms=T0, clock=now)
    tap = Tap(w, [NQ], until_s=7.0, targets=lambda _p: [PAGE], listener=factory, clock=now, log=lambda _t: None)
    reason = tap.run()
    w.close(9999, reason)
    assert reason == "window_end"
    assert _kinds(w.path) == ["start", "frame", "cover", "bbo", "cover", "end"]
    [(symbol, opened, _closed, reason)] = tap.coverage
    assert (symbol, opened) == (NQ, 1100) and reason.startswith("tab detached")
    s = summarize(w.path)
    assert (s.symbols[NQ].prints, len(s.symbols[NQ].coverage)) == (1, 1)


def test_a_silent_book_closes_coverage_at_its_last_message_not_when_the_silence_is_noticed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tap_module, "STALE_S", 3.0)
    later = {**DEPTH_MSG, "tsMs": 1795573858100, "data": {"bids": [["26013.50", "1.0"]], "asks": [["26016.25", "2.4286"]]}}
    events = [
        TapEvent("frame", "tab1", 1000, json.dumps(DEPTH_MSG)),
        TapEvent("frame", "tab1", 1100, json.dumps(later)),
    ]
    clock = [0.0]

    def now() -> float:
        clock[0] += 0.25
        return clock[0]

    def factory(t: Target, q: queue.Queue[TapEvent]) -> Listener:
        return FakeListener(t, q, events)

    w = DropWriter(tmp_path, [NQ], now_ms=T0, clock=now)
    tap = Tap(w, [NQ], until_s=8.0, targets=lambda _p: [PAGE], listener=factory, clock=now, log=lambda _t: None)
    tap.run()
    w.close(9999, "window_end")
    [(_symbol, opened, closed, reason)] = tap.coverage
    assert (opened, closed) == (1000, 1100) and reason.startswith("stale")
    assert clock[0] > 4.0
    assert [line["r"] for line in read_drop(w.path)[0] if line["k"] == "cover"] == [1000, 1100]


def test_tap_waits_quietly_when_chrome_is_not_running(tmp_path: Path) -> None:
    logs: list[str] = []
    clock = [0.0]

    def now() -> float:
        clock[0] += 1.0
        return clock[0]

    def no_chrome(_port: int) -> list[Target]:
        raise OSError("connection refused")

    w = DropWriter(tmp_path, [NQ], now_ms=T0, clock=now)
    Tap(w, [NQ], until_s=30.0, targets=no_chrome, clock=now, log=logs.append).run()
    w.close(0, "window_end")
    assert sum("debugging port" in line for line in logs) == 1
    assert _kinds(w.path) == ["start", "end"]


GC = "GC-PERP"


GC_DEPTH_MSG = {
    "channel": f"{GC}@depth_0.1",
    "data": {"bids": [["3552.3", "1.5"]], "asks": [["3552.6", "2.0"]]},
    "tsMs": 1795573858000,
}


def _gc(msg: Mapping[str, object]) -> dict[str, object]:
    return {**msg, "channel": str(msg["channel"]).replace(NQ, GC)}


def _book(ts: int, bid: str) -> str:
    return json.dumps({**DEPTH_MSG, "data": {"bids": [[bid, "1"]], "asks": [["26020.00", "1"]]}, "tsMs": ts})


def _bids(path: Path) -> list[object]:
    return [line["b"] for line in read_drop(path)[0] if line["k"] == "bbo"]


def test_a_late_copy_from_a_second_tab_never_makes_bid_ask_jump_back(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    r = FrameRouter(w, {NQ}, log=lambda _t: None)
    x, y = _book(100, "26013.00"), _book(200, "26014.00")
    for raw in (x, y, x, y):
        r.handle(raw, 1)
    w.close(2, "window_end")
    assert _bids(w.path) == ["26013.00", "26014.00"]
    assert r.counts.duplicates == 2


def test_two_different_books_in_the_same_millisecond_are_both_kept(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    r = FrameRouter(w, {NQ}, log=lambda _t: None)
    for raw in (_book(100, "26013.00"), _book(100, "26013.25"), _book(100, "26013.00")):
        r.handle(raw, 1)
    w.close(2, "window_end")
    assert _bids(w.path) == ["26013.00", "26013.25"]


def test_unknown_market_is_refused_up_front(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="pinned market"):
        FrameRouter(_writer(tmp_path), {"ES-PERP"}, log=lambda _t: None)


def test_a_second_tab_on_the_same_market_writes_nothing_twice(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    r = FrameRouter(w, {NQ}, log=lambda _t: None)
    for _tab in range(2):
        r.handle(json.dumps(PRINTS_MSG), 1)
        r.handle(json.dumps(TICKER_MSG), 2)
        r.handle(json.dumps(DEPTH_MSG), 3)
    w.close(4, "window_end")
    assert (r.counts.prints, r.counts.ticks, r.counts.bbo, r.counts.duplicates) == (1, 1, 1, 3)
    assert _kinds(w.path) == ["start", "frame", "frame", "bbo", "end"]


def test_a_batch_with_one_new_print_is_kept_whole_and_counted_once(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    r = FrameRouter(w, {NQ}, log=lambda _t: None)
    r.handle(json.dumps(PRINTS_MSG), 1)
    first = cast(list[dict[str, object]], PRINTS_MSG["data"])[0]
    both = {**PRINTS_MSG, "data": [first, {**first, "id": "next:1:0"}]}
    r.handle(json.dumps(both), 2)
    w.close(3, "window_end")
    assert (r.counts.prints, r.counts.duplicates) == (2, 0)
    assert summarize(w.path).symbols[NQ].prints == 2


def test_only_the_finest_book_proves_coverage(tmp_path: Path) -> None:
    w = _writer(tmp_path)
    covered: list[str] = []
    r = FrameRouter(w, {NQ, GC}, log=lambda _t: None, on_data=lambda s, _ms: covered.append(s))
    r.handle(json.dumps(_gc(TICKER_MSG)), 1)
    r.handle(json.dumps(PRINTS_MSG), 2)
    r.handle(json.dumps(COARSE_DEPTH_MSG), 3)
    assert covered == []
    r.handle(json.dumps(DEPTH_MSG), 4)
    r.handle(json.dumps(GC_DEPTH_MSG), 5)
    w.close(6, "window_end")
    assert covered == [NQ, GC]
    assert r.counts.other_book_steps == 1


def test_coarser_book_alone_never_counts_as_receiving(tmp_path: Path) -> None:
    events = [TapEvent("frame", "tab1", 1000 + i, json.dumps(COARSE_DEPTH_MSG)) for i in range(3)]
    clock = [0.0]

    def now() -> float:
        clock[0] += 0.25
        return clock[0]

    def factory(t: Target, q: queue.Queue[TapEvent]) -> Listener:
        return FakeListener(t, q, events)

    w = DropWriter(tmp_path, [NQ], now_ms=T0, clock=now)
    tap = Tap(w, [NQ], until_s=5.0, targets=lambda _p: [PAGE], listener=factory, clock=now, log=lambda _t: None)
    tap.run()
    w.close(9999, "window_end")
    assert tap.coverage == []
    assert _kinds(w.path) == ["start", "end"]


def test_coverage_is_per_market_and_follows_its_own_tab(tmp_path: Path) -> None:
    events = [
        TapEvent("frame", "nq-tab", 1000, json.dumps(DEPTH_MSG)),
        TapEvent("frame", "gc-tab", 1001, json.dumps(GC_DEPTH_MSG)),
        TapEvent("frame", "gc-tab", 1002, json.dumps(_gc(PRINTS_MSG))),
        TapEvent("detached", "gc-tab", 1003, "Inspector.detached"),
        TapEvent("frame", "nq-tab", 1004, json.dumps(PRINTS_MSG)),
    ]
    clock = [0.0]

    def now() -> float:
        clock[0] += 0.1
        return clock[0]

    def factory(t: Target, q: queue.Queue[TapEvent]) -> Listener:
        return FakeListener(t, q, events if t.id == "nq-tab" else [])

    tabs = [Target("nq-tab", PAGE.url, "NQ", PAGE.ws_url), Target("gc-tab", PAGE.url.replace("NQ", "GC"), "GC", PAGE.ws_url)]
    w = DropWriter(tmp_path, [NQ, GC], now_ms=T0, clock=now)
    tap = Tap(w, [NQ, GC], until_s=3.0, targets=lambda _p: tabs, listener=factory, clock=now, log=lambda _t: None)
    tap.run()
    w.close(9999, "window_end")
    by_symbol = {sym: reason for sym, _o, _c, reason in tap.coverage}
    assert by_symbol[GC].startswith("tab detached")
    assert by_symbol[NQ] == "window_end"
    s = summarize(w.path)
    assert (len(s.symbols[NQ].coverage), len(s.symbols[GC].coverage)) == (1, 1)


def test_a_second_recorder_is_refused_while_one_is_running(tmp_path: Path) -> None:
    lock = tmp_path / "drop" / ".tap.lock"
    with RecorderLock(tmp_path):
        with pytest.raises(AlreadyRecording, match="already running"), RecorderLock(tmp_path):
            pass
        assert lock.read_text() == str(os.getpid())
    assert not lock.exists()
    assert list(lock.parent.glob(".tap.lock.*")) == []


def test_a_crashed_recorders_lock_is_taken_over(tmp_path: Path) -> None:
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    lock = tmp_path / "drop" / ".tap.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text(str(dead.pid))
    with RecorderLock(tmp_path):
        assert lock.read_text() == str(os.getpid())
    assert not lock.exists()


class Kernel32:
    """Stands in for kernel32's process calls: each pid is "running", "ended" (opened through a
    handle something still holds) or "denied"; any other pid has no process."""

    def __init__(self, processes: dict[int, str]) -> None:
        self.processes = processes
        self.error = 0
        self.open: list[int] = []

    def OpenProcess(self, _access: int, _inherit: bool, pid: int) -> int | None:
        state = self.processes.get(pid)
        if state in (None, "denied"):
            self.error = 87 if state is None else 5  # ERROR_INVALID_PARAMETER, ERROR_ACCESS_DENIED
            return None
        self.open.append(pid)
        return pid

    def WaitForSingleObject(self, handle: int, _ms: int) -> int:
        return 0 if self.processes[handle] == "ended" else 0x102  # WAIT_OBJECT_0, WAIT_TIMEOUT

    def CloseHandle(self, handle: int) -> int:
        self.open.remove(handle)
        return 1


@pytest.mark.parametrize(
    ("state", "running"),
    [("running", True), ("ended", False), (None, False), ("denied", True)],
)
def test_windows_asks_windows_whether_the_lock_holder_runs(
    monkeypatch: pytest.MonkeyPatch, state: str | None, running: bool
) -> None:
    kernel32 = Kernel32({} if state is None else {4242: state})
    monkeypatch.setattr(lock_module, "_kernel32", lambda: (kernel32, lambda: kernel32.error))
    assert _running_windows(4242) is running
    assert kernel32.open == []


def test_the_recorder_stops_before_recording_anything_when_another_is_running(tmp_path: Path) -> None:
    with RecorderLock(tmp_path):
        assert main(["--minutes", "1", "--root", str(tmp_path)]) == 2
    assert list((tmp_path / "drop").glob("*/tap-*")) == []


def test_record_waits_for_its_start_holding_the_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    start = datetime.now(ET) + timedelta(hours=1)
    waited: list[datetime] = []

    def wait(target: datetime) -> None:
        assert (tmp_path / "drop" / ".tap.lock").exists()
        assert list((tmp_path / "drop").glob("*/tap-*")) == []
        waited.append(target)

    monkeypatch.setattr(tap_module, "sleep_until", wait)
    done = record([NQ], tmp_path, start=start, until=datetime.now(ET) - timedelta(seconds=1))
    assert waited == [start]
    assert done.reason == "window_end"
    lines, damaged = read_drop(done.path)
    assert not damaged and [line["k"] for line in lines] == ["start", "end"]
    assert not (tmp_path / "drop" / ".tap.lock").exists()


def test_a_crash_is_never_recorded_as_a_normal_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def crash(_self: Tap) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(Tap, "run", crash)
    with pytest.raises(RuntimeError, match="boom"):
        record([NQ], tmp_path, until=datetime.now(ET) + timedelta(hours=1))
    [path] = (tmp_path / "drop").glob("*/tap-*")
    assert read_drop(path)[0][-1]["reason"] == "error"


def test_a_crash_closes_coverage_as_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tap_module, "DISCOVER_EVERY_S", 0.0)
    clock = [0.0]
    found = iter([[PAGE]])

    def now() -> float:
        clock[0] += 0.25
        return clock[0]

    def targets(_port: int) -> list[Target]:
        try:
            return next(found)
        except StopIteration:
            raise RuntimeError("boom") from None

    def factory(t: Target, q: queue.Queue[TapEvent]) -> Listener:
        return FakeListener(t, q, [TapEvent("frame", "tab1", 1000, json.dumps(DEPTH_MSG))])

    w = DropWriter(tmp_path, [NQ], now_ms=T0, clock=now)
    tap = Tap(w, [NQ], until_s=60.0, targets=targets, listener=factory, clock=now, log=lambda _t: None)
    with pytest.raises(RuntimeError, match="boom"):
        tap.run()
    assert [(symbol, reason) for symbol, _o, _c, reason in tap.coverage] == [(NQ, "error")]


def test_record_refuses_an_unknown_market_before_writing_anything(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no pinned market settings"):
        record(["NOPE-PERP"], tmp_path)
    assert list(tmp_path.iterdir()) == []


class _Calls(list[tuple[datetime | None, datetime | None]]):
    def record(
        self, symbols: list[str], root: Path, *, start: datetime | None, until: datetime | None, port: int
    ) -> tap_module.Recording:
        self.append((start, until))
        return tap_module.Recording(root / "x", "interrupted")


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> _Calls:
    made = _Calls()
    monkeypatch.setattr(cli, "record", made.record)
    return made


def test_without_times_it_records_until_interrupted(tmp_path: Path, calls: _Calls) -> None:
    assert main(["--root", str(tmp_path)]) == 130
    assert calls == [(None, None)]


def test_a_daily_window_is_passed_on(tmp_path: Path, calls: _Calls) -> None:
    main(["--root", str(tmp_path), "--start", "18:00", "--end", "16:00"])
    ((start, until),) = calls
    assert start is not None and until is not None
    assert (start.strftime("%H:%M"), until.strftime("%H:%M")) == ("18:00", "16:00")


@pytest.mark.parametrize(
    "times", [["--start", "09:25"], ["--end", "15:35"], ["--start", "9:25", "--end", "15:35", "--minutes", "1"],
              ["--start", "noon", "--end", "15:35"]]
)
def test_times_that_dont_fit_together_are_refused(tmp_path: Path, calls: _Calls, times: list[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--root", str(tmp_path), *times])
    assert calls == []

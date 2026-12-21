"""VestBroker: bracket orders over vestpy, for a bot that mustn't block.

You hand it a Bracket: an entry, its stop loss and, if you like, a target. It sends the entry
through vestpy's Trader and reports what Vest does with it as BrokerEvents you pull with `drain()`.

Threading: vestpy's calls block while Vest confirms, and its events arrive on vestpy's own
threads, which may not call the trader. So one worker thread owns every Trader call and all
bracket state. Your commands and vestpy's events share one inbox, in arrival order; `submit`,
`cancel`, `flatten` and `on_event` only queue and return.

What comes from vestpy, unchanged:

- Vest takes the stop and the target in the entry's own order, and vestpy reports a fill only
  once Vest holds that stop. So `entry_fill` always comes with `protection_placed`, and both
  levels are fixed when you submit: neither can be priced from the fill.
- A stop or stop-limit entry waits inside vestpy, which clicks at the trigger. Nothing is on
  Vest until then.
- Sizes and prices are exact Decimals on the market's grid. vestpy refuses anything off it, and
  anything over your Limits; a refusal arrives here as `cancelled`.
- In a dry run (`connect()` without `live=True`) every entry ends `cancelled`, with the reason
  "dry run: nothing was sent".

What this adds:

- One bracket at a time: a new one is refused while another is waiting, open or unknown.
- Exits. Vest closing the position on its stop or target is `stop_fill` or `target_fill`; any
  other close (`flatten()`, or your own click on the page) is `flatten_fill`. So is one that
  happened while the page was disconnected: Vest never says how it closed, so its price and fee
  are None, and a CRITICAL line tells you to look it up.
- Nothing is guessed. If vestpy halts, or a send ends in anything but a clear answer, the
  bracket is left unknown: never reported cancelled, and every later entry is refused. Check
  the page, then start again.
- `flatten()` closes only the position this broker opened, by its id.

Limit and stop-limit entries go as GTC and keep a part fill (vestpy cancels the rest), so
`entry_fill.size` can be less than you asked for.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from queue import Empty, Queue
from typing import Literal

from vestpy.session import now_ms
from vestpy.trade import Refused, Rejected, Ticket, Trader
from vestpy.trade.account import STOP_LOSS, TAKE_PROFIT
from vestpy.trade.events import (
    Confirmed,
    Disarmed,
    Event,
    Halt,
    OrderFilled,
    PositionClosed,
    Resynced,
    Triggered,
)
from vestpy.trade.rules import Side

Direction = Literal["long", "short"]
EntryType = Literal["market", "limit", "stop", "stop_limit"]
EventKind = Literal["entry_fill", "protection_placed", "stop_fill", "target_fill", "flatten_fill", "cancelled"]

_Phase = Literal["armed", "open", "closed", "cancelled", "unknown"]
_BUSY: frozenset[_Phase] = frozenset({"armed", "open", "unknown"})
_WAKERS = (Confirmed, Disarmed, Triggered, Halt, OrderFilled, PositionClosed, Resynced)
_CLOSE_TIMEOUT_S = 30.0  # the worker may be inside a call that is waiting on Vest


@dataclass(frozen=True, slots=True)
class Bracket:
    """What to trade. `size` is in the market's own units, and every price must sit on its tick:
    vestpy refuses what doesn't, and nothing is rounded for you.

    Entry: `market`; a `limit` at `entry_price`; a `stop` that goes to market once the price
    reaches `entry_price`; or a `stop_limit` that at `entry_price` sends a limit at
    `entry_limit_price`, at or past the trigger.
    """

    direction: Direction
    size: Decimal
    stop_price: Decimal
    target_price: Decimal | None = None
    entry_type: EntryType = "market"
    entry_price: Decimal | None = None
    entry_limit_price: Decimal | None = None
    tag: str = ""

    def __post_init__(self) -> None:
        if (self.entry_type == "market") != (self.entry_price is None):
            raise ValueError("entry_price is required for limit, stop and stop_limit entries, and invalid for market")
        if (self.entry_type == "stop_limit") != (self.entry_limit_price is not None):
            raise ValueError("entry_limit_price is required for (and only for) stop_limit")


@dataclass(frozen=True, slots=True)
class BrokerEvent:
    kind: EventKind
    bracket_id: int
    direction: Direction
    at_ms: int
    price: Decimal | None = None  # fills; None on an exit nobody heard
    size: Decimal | None = None  # entry_fill: what Vest filled
    fee: Decimal | None = None  # fills, in dollars
    stop_price: Decimal | None = None  # protection_placed
    target_price: Decimal | None = None  # protection_placed
    reason: str = ""  # cancelled, and an exit nobody heard


@dataclass(frozen=True, slots=True)
class _Submit:
    bracket_id: int
    bracket: Bracket


@dataclass(frozen=True, slots=True)
class _Cancel:
    bracket_id: int


@dataclass(frozen=True, slots=True)
class _Flatten:
    pass


@dataclass(frozen=True, slots=True)
class _Vest:
    event: Event


_STOP = object()


@dataclass(slots=True)
class _State:
    id: int
    bracket: Bracket
    phase: _Phase = "unknown"  # until the send has a clear answer
    ticket: Ticket | None = None
    dropped: str | None = None  # why we dropped it, once we have
    position_id: str | None = None
    closing: bool = False
    exit_fees: dict[str, Decimal] = field(default_factory=dict[str, Decimal])


class VestBroker:
    def __init__(self, *, on_status: Callable[[str], None] | None = None, poll_s: float = 0.25) -> None:
        """`on_status` hears what needs a person, each line starting "CRITICAL"."""
        self._status: Callable[[str], None] = on_status or (lambda _text: None)
        self._poll_s = poll_s
        self._lock = threading.Lock()
        self._next_id = 1
        self._outbox: deque[BrokerEvent] = deque()
        self._inbox: Queue[object] = Queue()
        self._trader: Trader | None = None
        self._worker: threading.Thread | None = None
        self._closed = False
        # Owned by the worker.
        self._brackets: dict[int, _State] = {}
        self._by_position: dict[str, int] = {}
        self._unclaimed: dict[str, list[Event]] = {}

    def start(self, trader: Trader) -> None:
        """Start the worker on a connected trader. `connect()` must already have `on_event`."""
        if self._closed or self._worker is not None:
            raise RuntimeError("VestBroker.start() after start() or close()")
        self._trader = trader
        self._worker = threading.Thread(target=self._run, name="vest-broker", daemon=True)
        self._worker.start()

    def close(self, timeout_s: float = _CLOSE_TIMEOUT_S) -> None:
        """Stop the worker. It cancels and closes nothing: leaving `connect()` drops a waiting
        stop entry, and an open position stays on Vest with its stop."""
        if self._closed:
            return
        self._closed = True
        if self._worker is None:
            return
        self._inbox.put(_STOP)
        self._worker.join(timeout=timeout_s)
        if self._worker.is_alive():
            self._status(f"CRITICAL the broker's worker is still busy after {timeout_s:.0f} s; check the page")

    # Your thread

    def submit(self, bracket: Bracket) -> int:
        """Queue a bracket and return its id. What becomes of it comes through `drain()`."""
        with self._lock:
            bracket_id = self._next_id
            self._next_id += 1
        self._inbox.put(_Submit(bracket_id, bracket))
        return bracket_id

    def cancel(self, bracket_id: int) -> None:
        """Drop an entry that hasn't filled. One that has is left alone."""
        self._inbox.put(_Cancel(bracket_id))

    def flatten(self) -> None:
        """Drop a waiting entry, and close the position this broker opened."""
        self._inbox.put(_Flatten())

    def drain(self) -> list[BrokerEvent]:
        with self._lock:
            out = list(self._outbox)
            self._outbox.clear()
        return out

    # vestpy's threads

    def on_event(self, event: Event) -> None:
        """Give this to `connect(on_event=...)`, or call it from your own listener."""
        if isinstance(event, _WAKERS):
            self._inbox.put(_Vest(event))

    # The worker

    def _run(self) -> None:
        while True:
            try:
                msg = self._inbox.get(timeout=self._poll_s)
            except Empty:
                msg = None
            if msg is _STOP:
                return
            if msg is not None:
                self._safely(lambda m=msg: self._dispatch(m), f"on {type(msg).__name__}")
            self._safely(self._tend, "tending the waiting entry")

    def _safely(self, work: Callable[[], None], doing: str) -> None:
        try:
            work()
        except Exception as e:  # the worker must outlive one bad message
            self._status(f"CRITICAL the broker failed {doing}: {type(e).__name__}: {e}")

    def _dispatch(self, msg: object) -> None:
        if isinstance(msg, _Submit):
            self._tend()
            self._do_submit(msg.bracket_id, msg.bracket)
        elif isinstance(msg, _Cancel):
            b = self._brackets.get(msg.bracket_id)
            if b is not None and b.phase == "armed":
                self._drop(b, "cancelled by the bot")
        elif isinstance(msg, _Flatten):
            self._do_flatten()
        elif isinstance(msg, _Vest):
            self._tend()
            self._on_vest(msg.event)

    def _need_trader(self) -> Trader:
        if self._trader is None:
            raise RuntimeError("VestBroker has no trader: call start()")
        return self._trader

    def _do_submit(self, bracket_id: int, bracket: Bracket) -> None:
        trader = self._need_trader()
        busy = next((x.id for x in self._brackets.values() if x.phase in _BUSY), None)
        b = _State(bracket_id, bracket)
        self._brackets[bracket_id] = b
        if busy is not None:
            self._cancelled(b, f"bracket {busy} is still waiting, open or unknown")
            return
        if trader.halted is not None:
            self._cancelled(b, f"vestpy is halted: {trader.halted}")
            return
        try:
            ticket = self._send(trader, bracket)
        except Refused as e:
            self._cancelled(b, f"refused: {e}")
            return
        except Rejected as e:
            self._cancelled(b, f"Vest rejected it: {e}")
            return
        except Exception as e:  # Halted, or anything vestpy couldn't explain
            self._unknown(b, f"{type(e).__name__} while sending: {e}")
            return
        if bracket.entry_type == "market":
            self._settle(b, ticket)
        else:
            b.phase, b.ticket = "armed", ticket

    def _send(self, trader: Trader, bracket: Bracket) -> Ticket:
        side: Side = "buy" if bracket.direction == "long" else "sell"
        size, sl, tp = bracket.size, bracket.stop_price, bracket.target_price
        if bracket.entry_type == "market":
            return trader.market(side, size, sl=sl, tp=tp)
        assert bracket.entry_price is not None
        if bracket.entry_type == "stop":
            return trader.stop(side, size, bracket.entry_price, sl=sl, tp=tp)
        if bracket.entry_type == "stop_limit":
            assert bracket.entry_limit_price is not None
            return trader.stop_limit(side, size, bracket.entry_price, bracket.entry_limit_price, sl=sl, tp=tp, keep_part=True)
        return trader.limit(side, size, bracket.entry_price, sl=sl, tp=tp, tif="GTC", keep_part=True)

    def _tend(self) -> None:
        for b in list(self._brackets.values()):
            if b.phase == "armed":
                self._poll(b)

    def _poll(self, b: _State) -> None:
        assert b.ticket is not None
        try:
            result: Ticket | Exception | None = self._need_trader().wait_filled(b.ticket, 0)
        except Exception as e:  # wait_filled raises what ended the entry
            result = e
        if result is not None:
            self._settle(b, result)

    def _drop(self, b: _State, why: str) -> None:
        assert b.ticket is not None
        b.dropped = why
        try:
            self._need_trader().drop(b.ticket)
        except Refused:
            pass  # it triggered first: the poll says how it ended
        except Exception as e:
            self._status(f"CRITICAL couldn't drop bracket {b.id}'s entry: {type(e).__name__}: {e}")
        self._poll(b)

    def _settle(self, b: _State, result: Ticket | Exception) -> None:
        if isinstance(result, Ticket):
            if result.order is None:
                self._cancelled(b, "dry run: nothing was sent")
            else:
                self._filled(b, result)
        elif isinstance(result, Refused):
            self._cancelled(b, b.dropped or f"refused: {result}")
        elif isinstance(result, Rejected):
            self._cancelled(b, b.dropped or f"Vest rejected it: {result}")
        else:
            self._unknown(b, f"{type(result).__name__}: {result}")

    def _filled(self, b: _State, ticket: Ticket) -> None:
        order = ticket.order
        assert order is not None
        if order.fill_price is None:
            self._unknown(b, f"Vest confirmed order {order.order_id} without a fill price")
            return
        b.phase, b.ticket, b.position_id = "open", ticket, order.position_id
        self._by_position[order.position_id] = b.id
        self._emit(b, "entry_fill", price=order.fill_price, size=order.executed, fee=order.fee)
        self._emit(b, "protection_placed", stop_price=b.bracket.stop_price, target_price=b.bracket.target_price)
        held, self._unclaimed = self._unclaimed.pop(order.position_id, []), {}
        for event in held:
            self._on_vest(event)

    def _do_flatten(self) -> None:
        trader = self._need_trader()
        for b in list(self._brackets.values()):
            if b.phase == "armed":
                self._drop(b, "dropped by flatten()")
        for b in self._brackets.values():
            if b.phase != "open" or b.closing or b.position_id is None:
                continue
            b.closing = True
            try:
                trader.close(b.position_id)
            except Exception as e:
                b.closing = False
                self._status(f"CRITICAL couldn't close bracket {b.id}'s position: {type(e).__name__}: {e}; check the page")

    def _on_vest(self, event: Event) -> None:
        if isinstance(event, Halt):
            self._status(f"CRITICAL vestpy halted: {event.why}")
        elif isinstance(event, OrderFilled):
            order = event.order
            if not order.opening and (b := self._bracket_of(order.position_id, event)) is not None:
                b.exit_fees[order.order_id] = order.fee
        elif isinstance(event, PositionClosed):
            closed = event.position
            b = self._bracket_of(closed.position_id, event)
            if b is None or b.phase != "open":
                return
            kind: EventKind = (
                "stop_fill" if closed.close_reason == STOP_LOSS
                else "target_fill" if closed.close_reason == TAKE_PROFIT
                else "flatten_fill"
            )
            b.phase = "closed"
            fee = sum(b.exit_fees.values(), Decimal(0))
            self._emit(b, kind, at_ms=event.at_ms, price=closed.close_price, fee=fee)
        elif isinstance(event, Resynced):
            for gone in event.gone:
                b = self._bracket_of(gone.position_id, event)
                if b is None or b.phase != "open":
                    continue
                b.phase = "closed"
                why = "closed while the page was disconnected"
                self._emit(b, "flatten_fill", at_ms=event.at_ms, reason=why)
                self._status(f"CRITICAL bracket {b.id}'s position {why}; check the page for how, and at what price")

    def _bracket_of(self, position_id: str, event: Event) -> _State | None:
        """The bracket holding that position. While an entry waits, an event for a position
        nobody holds yet is kept: Vest can report a fill's exit before vestpy confirms the fill."""
        bracket_id = self._by_position.get(position_id)
        if bracket_id is not None:
            return self._brackets[bracket_id]
        if any(b.phase == "armed" for b in self._brackets.values()):
            self._unclaimed.setdefault(position_id, []).append(event)
        return None

    def _cancelled(self, b: _State, reason: str) -> None:
        b.phase = "cancelled"
        self._unclaimed.clear()
        self._emit(b, "cancelled", reason=reason)

    def _unknown(self, b: _State, why: str) -> None:
        b.phase = "unknown"
        self._status(f"CRITICAL bracket {b.id}'s state is unknown ({why}); no new entries; check the page")

    def _emit(
        self,
        b: _State,
        kind: EventKind,
        *,
        at_ms: int | None = None,
        price: Decimal | None = None,
        size: Decimal | None = None,
        fee: Decimal | None = None,
        stop_price: Decimal | None = None,
        target_price: Decimal | None = None,
        reason: str = "",
    ) -> None:
        event = BrokerEvent(
            kind, b.id, b.bracket.direction, now_ms() if at_ms is None else at_ms,
            price, size, fee, stop_price, target_price, reason,
        )
        with self._lock:
            self._outbox.append(event)

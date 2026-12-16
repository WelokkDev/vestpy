"""Everything worth knowing, as typed events: what the trader does, and what Vest reports.

Pass a listener to `connect(on_event=...)`; the default prints every event but ticks. It is
called on vestpy's own threads, one event at a time, and the trader waits for it:
keep it quick, never let it block (a full queue), and never call the trader from it,
except `health()`. Put the event on a queue and act on it from your own thread.

Vest's events cover the whole account, the user's own clicks included. A stop or
target hit is a `PositionClosed` whose `position.closed_by_exit` is true; its
`close_reason` says which (`STOP_LOSS` or `TAKE_PROFIT` in `vestpy.trade.account`).

`HealthChanged` says when `Trader.health()` changes state or reasons: see
`vestpy.trade.health_watch`.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from vestpy.session import log, now_ms
from vestpy.trade.account import AccountState, AccountUpdate, Order, Position
from vestpy.trade.health import Health
from vestpy.trade.rules import Ticket


@dataclass(frozen=True, slots=True, kw_only=True)
class Event:
    at_ms: int = field(default_factory=now_ms)


# What the trader does


@dataclass(frozen=True, slots=True)
class Connected(Event):
    account: str
    live: bool
    awake: bool

    def __str__(self) -> str:
        said = f"connected to {self.account} ({'LIVE' if self.live else 'dry run'})"
        return f"{said}, keeping the computer awake" if self.awake else f"{said}; the computer may sleep"


@dataclass(frozen=True, slots=True)
class Armed(Event):
    """A stop entry is waiting for its trigger, with the form filled."""

    ticket: Ticket

    def __str__(self) -> str:
        return f"armed: {self.ticket}"


@dataclass(frozen=True, slots=True)
class StillArmed(Event):
    """A stop entry kept through the page reconnecting: the price it watches came back short of its trigger."""

    ticket: Ticket
    price: str  # the ask (buy) or bid (sell) once the page was back

    def __str__(self) -> str:
        return f"still armed after the reconnect, the price at {self.price}: {self.ticket}"


@dataclass(frozen=True, slots=True)
class Triggered(Event):
    ticket: Ticket
    price: str  # the ask (buy) or bid (sell) that reached the trigger

    def __str__(self) -> str:
        return f"triggered at {self.price}: {self.ticket}"


@dataclass(frozen=True, slots=True)
class Disarmed(Event):
    """A stop entry was dropped before anything was sent."""

    ticket: Ticket
    why: str

    def __str__(self) -> str:
        return f"disarmed ({self.why}): {self.ticket}"


@dataclass(frozen=True, slots=True)
class Sent(Event):
    """The order was clicked; `at_ms` is the moment before the click. Told after it, so a slow listener can't delay it."""

    ticket: Ticket

    def __str__(self) -> str:
        return f"sent: {self.ticket}"


@dataclass(frozen=True, slots=True)
class Confirmed(Event):
    """Vest confirmed the entry, and its stop: active if it filled, waiting if it rests."""

    ticket: Ticket

    def __str__(self) -> str:
        return f"confirmed: {self.ticket}"


@dataclass(frozen=True, slots=True)
class Halt(Event):
    why: str

    def __str__(self) -> str:
        return f"HALTED: {self.why}"


@dataclass(frozen=True, slots=True)
class Note(Event):
    """Anything else worth a line: dry runs, and steps that didn't work."""

    text: str

    def __str__(self) -> str:
        return self.text


@dataclass(frozen=True, slots=True)
class CallTimed(Event):
    """How long a trader call took, with `connect(timing=True)`. Times are this machine's clock
    in ms: asked for at `queued_ms` (None for a stop entry firing at its trigger), begun on the
    page's thread at `started_ms`, returned or raised at `ended_ms`. `steps` are (name, ms)."""

    call: str
    queued_ms: int | None
    started_ms: int
    ended_ms: int
    steps: tuple[tuple[str, int], ...]
    outcome: str

    def __str__(self) -> str:
        waited = "" if self.queued_ms is None else f"waited {(self.started_ms - self.queued_ms) / 1000:.2f} s, "
        parts: list[str] = []
        last = self.started_ms
        for name, at in self.steps:
            parts.append(f"{name} {at - last}")
            last = at
        steps = f" [{', '.join(parts)} ms]" if parts else ""
        return f"timing: {self.call} {waited}ran {(self.ended_ms - self.started_ms) / 1000:.2f} s, {self.outcome}{steps}"


@dataclass(frozen=True, slots=True)
class PageStep(Event):
    """A job on the page's thread, or an idle step slower than `SLOW_STEP_MS`, with
    `connect(timing=True)`. Times as in `CallTimed`; `queued_ms` is None for an idle step."""

    doing: str
    queued_ms: int | None
    started_ms: int
    ended_ms: int

    def __str__(self) -> str:
        waited = "idle step" if self.queued_ms is None else f"waited {(self.started_ms - self.queued_ms) / 1000:.2f} s"
        return f"page: {self.doing} ({waited}, ran {(self.ended_ms - self.started_ms) / 1000:.2f} s)"


@dataclass(frozen=True, slots=True)
class HealthChanged(Event):
    """`Trader.health()` changed state, or the reasons for it. A waiting reason is told only once
    it has lasted a few seconds, so this can say less than `Trader.health()` does at the same
    moment: see `vestpy.trade.health_watch`."""

    health: Health

    def __str__(self) -> str:
        return f"health: {self.health}"


@dataclass(frozen=True, slots=True)
class Resynced(Event):
    """The page got its account socket back, and the account was checked against what Vest lists."""

    gone: tuple[Position, ...]  # closed while disconnected: Vest no longer lists them, and how isn't known
    found: tuple[Position, ...]  # listed by Vest, never seen: opened before connecting, or while disconnected
    down_s: float

    def __str__(self) -> str:
        said = f"account socket back after {self.down_s:.0f} s"
        if not (self.gone or self.found):
            return f"{said}: Vest lists the account as vestpy had it"
        parts = [f"closed while disconnected: {p.position_id}" for p in self.gone]
        parts += [f"found open: {p.position_id} {p.side} {p.quantity}" for p in self.found]
        return f"{said}; " + "; ".join(parts)


# What Vest reports


@dataclass(frozen=True, slots=True)
class OrderPlaced(Event):
    order: Order

    def __str__(self) -> str:
        o = self.order
        at = "" if o.order_type == "market" else f" at {o.price}"
        return f"Vest: order {o.order_id} placed, {o.side} {o.quantity} {o.order_type}{at}"


@dataclass(frozen=True, slots=True)
class OrderFilled(Event):
    """Some or all of an order filled; `order.executed` says how much so far."""

    order: Order

    def __str__(self) -> str:
        o = self.order
        return f"Vest: order {o.order_id} filled {o.executed} of {o.quantity} at {o.fill_price}"


@dataclass(frozen=True, slots=True)
class OrderEnded(Event):
    """Cancelled, rejected, failed or expired."""

    order: Order

    def __str__(self) -> str:
        o = self.order
        return f"Vest: order {o.order_id} {o.status}, {o.executed} of {o.quantity} filled"


@dataclass(frozen=True, slots=True)
class PositionClosed(Event):
    position: Position

    def __str__(self) -> str:
        p = self.position
        return f"Vest: position {p.position_id} closed ({p.close_reason}) at {p.close_price}, pnl {p.pnl}, fees {p.fee}"


def reported(state: AccountState, update: AccountUpdate) -> list[Event]:
    """What changed in `update`, compared with what the feed knew before it."""
    events: list[Event] = []
    for o in update.orders:
        was = state.orders.get(o.order_id)
        if was is None:
            events.append(OrderPlaced(o))
        if o.executed > (0 if was is None else was.executed):
            events.append(OrderFilled(o))
        if o.never_filled and (was is None or not was.never_filled):
            events.append(OrderEnded(o))
    for p in update.positions:
        was = state.positions.get(p.position_id)
        # An entry that never filled closes a position of size 0: nothing to report.
        if p.closed and p.quantity > 0 and (was is None or not was.closed):
            events.append(PositionClosed(p))
    return events


def print_event(event: Event) -> None:
    log(str(event))


_inside = threading.local()


def in_listener() -> bool:
    return bool(getattr(_inside, "listening", False))


class Emitter:
    """Hands events to one listener, one at a time, from whichever thread they come."""

    def __init__(self, listener: Callable[[Event], None]) -> None:
        self._listener = listener
        self._lock = threading.Lock()

    def __call__(self, event: Event) -> None:
        self.emit_if(lambda: event)

    def emit_if(self, make: Callable[[], Event | None]) -> None:
        """Make an event in its turn, and hand it over unless there is nothing to tell.

        It is made under the listener's lock, so what it says is ordered with every other
        event. `make` must take no other lock: the feed holds its own while it hands one over.
        """
        with self._lock:
            event = make()
            if event is None:
                return
            _inside.listening = True
            try:
                self._listener(event)
            except Exception as e:  # a broken listener must not stop the trader
                print(f"vestpy: the event listener raised {type(e).__name__}: {e}", file=sys.stderr)
            finally:
                _inside.listening = False

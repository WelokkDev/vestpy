"""Place, cancel and close orders on Vest by driving your own open page.

Not live unless asked: without `live=True` it fills the form, checks it and clears
it. When live it clicks once, never retries, and believes only the account feed.
Anything it can't explain halts it, and a halted trader can only cancel and close.

Every entry carries a stop loss, sent in the same order. If Vest fills an entry
without confirming that stop, the position is closed at once. A resting limit's
stop is only checked on its fill by `wait_filled`.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import NoReturn

from vestpy.markets import Market
from vestpy.session import log as print_log
from vestpy.trade.account import Order, Position
from vestpy.trade.feed import LiveFeed
from vestpy.trade.form import OrderForm
from vestpy.trade.rules import Entry, Limits, Refused, Side, trading, worst_loss

OPENING = "POSITION_ORDER_TYPE_OPEN"
NEVER_FILLED = ("cancelled", "rejected", "failed", "expired")
ENDED = ("filled", *NEVER_FILLED)
EXIT_GONE = ("CANCELED", "COMPLETED")


class Rejected(Exception):
    """Vest refused or cancelled the order, and none of it filled."""


class Halted(Exception):
    """The trader can't explain the account's state and has stopped."""


@dataclass(frozen=True, slots=True)
class Ticket:
    """An entry and what Vest confirmed. A dry run has no order."""

    entry: Entry
    worst_loss: Decimal
    order: Order | None = None
    position: Position | None = None

    def __str__(self) -> str:
        got = "" if self.order is None else f": {self.order.status} at {self.order.fill_price or '-'}"
        return f"{self.entry} (worst loss ${self.worst_loss:.4f}){got}"


class Trader:
    def __init__(
        self,
        form: OrderForm,
        feed: LiveFeed,
        limits: Limits,
        market: Market,
        *,
        live: bool = False,
        wait_s: float = 5.0,
        log: Callable[[str], None] = print_log,
    ) -> None:
        self._form = form
        self._feed = feed
        self._limits = limits
        self._market = market
        self._trading = trading(market)
        self._live = live
        self._wait_s = wait_s
        self._log = log
        self.halted: str | None = None

    def _halt(self, why: str) -> NoReturn:
        self.halted = self.halted or why
        self._log(f"HALTED: {why}")
        raise Halted(why)

    def _refuse_if_halted(self) -> None:
        if self.halted is not None:
            raise Halted(self.halted)

    def _page_says(self) -> str:
        try:
            return f"page says: {self._form.notices() or 'nothing'}"
        except Exception:
            return "page unreadable"

    # -- checks ---------------------------------------------------------------

    def _wrong_page(self) -> str | None:
        if self._form.path() not in self._trading.pages:
            return f"the tab is on {self._form.path()}, not {self._trading.pages[0]}"
        if not self._form.account().endswith(self._limits.account):
            return f"the page is on {self._form.account()!r}, not {self._limits.account!r}"
        if self._form.dialog_open():
            return "a pop-up is open on the page"
        return None

    def _check_flat(self) -> None:
        shown = self._form.count("active-positions"), self._form.count("open-orders")
        committed = self._form.committed()
        if shown != (0, 0) or committed != (0, 0):
            raise Refused(
                f"the page shows {shown[0]} positions (${committed[0]}) and {shown[1]} orders (${committed[1]});"
                " it must show none"
            )
        if self._feed.look(lambda: bool(self._feed.state.open_positions() or self._feed.state.resting_orders())):
            raise Refused("the account feed shows an open position or order")

    def _check_ready(self) -> None:
        problem = self._feed.problem() or self._wrong_page()
        if problem is not None:
            raise Refused(problem)
        self._check_flat()

    def _check_entry(self, entry: Entry) -> Decimal:
        """Everything that must hold before an entry; returns its worst loss."""
        self._check_ready()
        if self._feed.book is None:
            raise Refused("no bid/ask yet")
        loss = worst_loss(entry, self._market, self._limits, self._feed.book)
        left = self._form.drawdown_left()
        if loss >= left:
            raise Refused(f"the stop would lose ${loss:.2f}, and the account closes after ${left}")
        return loss

    def _check_form(self, entry: Entry) -> None:
        """Compare the form with what was asked, giving the page a moment to recalculate."""
        until = time.monotonic() + min(1.0, self._wait_s)
        while (problem := self._form_problem(entry)) is not None:
            if time.monotonic() >= until:
                raise Refused(problem)
            time.sleep(0.05)

    def _form_problem(self, entry: Entry) -> str | None:
        got = self._form.read()
        if got != (expected := got.expected(entry, self._trading.size_unit)):
            return f"the form shows {got}, not {expected}"
        if got.leverage > self._limits.max_leverage:
            return f"leverage is {got.leverage}x, over the limit of {self._limits.max_leverage}x"
        book = self._feed.book
        if book is None:
            return "no bid/ask"
        value = entry.size * (entry.price or (Decimal(book.bid) + Decimal(book.ask)) / 2)
        if got.order_value is None or abs(got.order_value - value) > max(value * Decimal("0.01"), Decimal("0.02")):
            return f"the form says the order is worth {got.order_value}, expected about {value:.2f}"
        if not self._form.can_submit(entry.side):
            return f"the page won't accept the order ({self._page_says()})"
        return None

    # -- entries --------------------------------------------------------------

    def market(self, side: Side, size: Decimal, *, sl: Decimal, tp: Decimal | None = None) -> Ticket:
        """All or nothing (FOK), so there is never a part-filled entry."""
        return self._enter(Entry(side, size, sl, tp, None, "FOK"))

    def limit(self, side: Side, size: Decimal, price: Decimal, *, sl: Decimal, tp: Decimal | None = None) -> Ticket:
        """Post-only (ALO): Vest rejects it rather than let it fill on arrival. Follow with `wait_filled`."""
        return self._enter(Entry(side, size, sl, tp, price, "ALO"))

    def _enter(self, entry: Entry) -> Ticket:
        self._refuse_if_halted()
        self._check_entry(entry)
        try:
            self._form.fill(entry, self._trading.size_unit)
            ticket = Ticket(entry, self._check_entry(entry))  # again: filling took a second or two
            self._check_form(entry)
        except Exception:
            self._clear_form()
            raise
        if self._live:
            return self._send(ticket)
        self._clear_form()
        self._log(f"dry run, not sent: {ticket}")
        return ticket

    def _clear_form(self) -> None:
        """Empty the size box, so a filled form isn't left one click from an order."""
        try:
            self._form.clear()
        except Exception as e:
            self._log(f"couldn't clear the form ({type(e).__name__}); clear it on the page")

    def _send(self, ticket: Ticket) -> Ticket:
        seen = self._feed.look(lambda: len(self._feed.updates))
        self._log(f"sending: {ticket}")
        try:
            self._form.submit(ticket.entry.side)
        except Refused:
            self._clear_form()
            raise
        except Exception as e:
            self._halt(f"the click may have gone through ({type(e).__name__}: {e}); check the page")
        order = self._feed.wait_for(lambda: self._placed(ticket.entry, seen), self._wait_s)
        if order is None:
            self._halt(f"no such order appeared within {self._wait_s:g} s of the click; check the page ({self._page_says()})")
        return self._confirm(ticket, order)

    def _placed(self, entry: Entry, seen: int) -> Order | None:
        """The entry's own order. Someone else's order, or a different size, isn't it."""
        asked = (OPENING, self._market.symbol, entry.side, entry.size, entry.kind)
        orders = (o for update in self._feed.updates[seen:] for o in update.orders)
        return next((o for o in orders if (o.purpose, o.symbol, o.side, o.quantity, o.order_type) == asked), None)

    def wait_filled(self, ticket: Ticket, timeout_s: float) -> Ticket | None:
        """Wait for a resting limit to fill and its stop to go active; None if it is still resting.

        Nothing else checks that stop: keep calling this until it returns a ticket, or cancel.
        """
        if ticket.order is None:
            return None
        order_id = ticket.order.order_id

        def moved() -> Order | None:
            order = self._feed.state.orders[order_id]
            return order if order.status != "accepted" or order.executed else None

        order = self._feed.wait_for(moved, timeout_s)
        if self._feed.broken is not None:
            self._halt(f"{self._feed.broken}, and a limit order is out there; check the page")
        return None if order is None else self._confirm(ticket, order)

    def _confirm(self, ticket: Ticket, order: Order) -> Ticket:
        """Believe the entry only once Vest confirms it and its stop. Otherwise undo it and halt."""
        try:
            confirmed = self._confirmed(ticket, order)
        except Rejected:
            raise
        except Exception as e:
            self._log(f"undoing the entry: {e}")
            self._attempt(lambda: self._cancel_if_resting(order.order_id))
            self._attempt(lambda: self._close_if_open(order.position_id))
            self._halt(f"{e}; check the page")
        self._log(f"confirmed: {confirmed}")
        return confirmed

    def _confirmed(self, ticket: Ticket, order: Order) -> Ticket:
        state, entry = self._feed.state, ticket.entry
        settled = ENDED if entry.price is None else ("accepted", *ENDED)

        def settle() -> Order | None:
            now = state.orders[order.order_id]
            return now if now.status in settled else None

        self._feed.wait_for(settle, self._wait_s)
        order = self._feed.look(lambda: state.orders[order.order_id])
        resting = order.status == "accepted" and not order.executed
        if order.status in NEVER_FILLED and not order.executed:
            raise Rejected(f"{order.status} ({self._page_says()})")
        if order.status not in settled or (order.executed != entry.size and not resting):
            raise RuntimeError(f"the entry is {order.status} with {order.executed} of {entry.size} filled")
        if self._feed.wait_for(lambda: self._protected(order, entry, resting) or None, self._wait_s) is None:
            raise RuntimeError(f"the entry is {order.status}, but its stop isn't confirmed")
        position = self._feed.look(lambda: state.positions.get(order.position_id))
        return replace(ticket, order=order, position=position)

    def _protected(self, order: Order, entry: Entry, resting: bool) -> bool:
        position = self._feed.state.positions.get(order.position_id)
        if position is not None and position.status == "closed":
            return position.close_reason in ("stop_loss", "take_profit")
        wanted = {("stop_loss", entry.sl)}
        if entry.tp is not None:
            wanted.add(("take_profit", entry.tp))
        good = ("CREATED", "ACTIVATED") if resting else ("ACTIVATED",)
        exits = self._feed.state.exits_of(order.position_id)
        return wanted <= {(e.kind, e.trigger) for e in exits if e.event in good and e.execution == "market"}

    # -- exits ----------------------------------------------------------------

    def cancel(self, order_id: str) -> Order | None:
        """Cancel a resting order. If any of it filled first, that position is closed too."""

        def ended() -> Order | None:
            order = self._feed.state.orders.get(order_id)
            return order if order is not None and order.status in ENDED else None

        order = self._press("cancel the order", lambda: self._form.press_cancel(order_id), ended)
        if order is not None and order.executed:
            self._close_if_open(order.position_id)
            self._halt(f"{order.executed} filled before the cancel, and was closed")
        return order

    def close(self, position_id: str) -> Position | None:
        """Close a position at market. Works when halted, and checks no stop is left behind."""
        state = self._feed.state

        def closed() -> Position | None:
            position = state.positions.get(position_id)
            return position if position is not None and position.status == "closed" else None

        def no_exits() -> bool | None:
            return all(e.event in EXIT_GONE for e in state.exits_of(position_id)) or None

        position = self._press("close the position", lambda: self._form.press_close(position_id), closed)
        if position is None:
            return None
        if self._feed.wait_for(no_exits, self._wait_s) is None:
            self._halt("the position closed but a stop or target is still there; check the page")
        self._log(f"closed at {position.close_price} ({position.close_reason}), pnl {position.pnl}, fees {position.fee}")
        return position

    def _press[T](self, doing: str, press: Callable[[], None], done: Callable[[], T | None]) -> T | None:
        """Press one button and wait for the feed to show it worked; anything else halts."""
        if not self._live:
            self._log(f"dry run, didn't {doing}")
            return None
        try:
            problem = self._wrong_page()
            if problem is None:
                press()
        except Exception as e:
            problem = f"{type(e).__name__}: {e}"
        if problem is not None:
            self._halt(f"couldn't {doing} ({problem}); do it on the page")
        result = self._feed.wait_for(done, self._wait_s)
        if result is None:
            self._halt(f"tried to {doing}, but it wasn't confirmed; check the page ({self._page_says()})")
        return result

    def _cancel_if_resting(self, order_id: str) -> None:
        if self._feed.look(lambda: self._feed.state.orders[order_id].status) not in ENDED:
            self.cancel(order_id)

    def _close_if_open(self, position_id: str) -> None:
        def is_open() -> bool:
            state = self._feed.state
            position = state.positions.get(position_id)
            filled = any(o.executed for o in state.orders.values() if o.position_id == position_id)
            return filled and (position is None or position.status != "closed")

        if self._feed.look(is_open):
            self.close(position_id)

    def _attempt(self, act: Callable[[], object]) -> None:
        try:
            act()
        except Exception as e:
            self._log(f"that didn't work ({type(e).__name__}: {e})")

    def flatten(self) -> None:
        """Cancel every order we know of, close every position the page shows, then check it worked."""
        for order in self._feed.look(self._feed.state.resting_orders):
            self._attempt(lambda o=order: self.cancel(o.order_id))
        for position_id in self._form.position_ids():
            self._attempt(lambda p=position_id: self.close(p))
        if self._live:
            try:
                self._check_flat()
            except Refused as e:
                self._halt(f"not flat: {e}")

    def set_leverage(self, value: int) -> None:
        self._refuse_if_halted()
        if value > self._limits.max_leverage:
            raise Refused(f"{value}x is over the limit of {self._limits.max_leverage}x")
        self._check_ready()
        if not self._live:
            self._log(f"dry run, leverage stays {self._form.leverage()}x")
            return
        try:
            self._form.set_leverage(value)
        except Refused:
            raise
        except Exception as e:
            self._halt(f"changing leverage failed ({type(e).__name__}: {e}); check the page")

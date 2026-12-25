"""Place, cancel and close orders on Vest by driving your own open page.

Not live unless asked: without `live=True` it fills the form, checks it and clears
it. When live it clicks once, never retries, and believes only the account feed.
Anything it can't explain halts it, and a halted trader can only cancel and close.

Every entry carries a stop loss, sent in the same order. If Vest fills an entry
without confirming that stop, the position is closed at once.

One entry works at a time, and only from flat: a stop entry waiting for its
trigger, or a limit resting on Vest. The trader watches it between calls. A stop
entry fills the form when it is armed; once the price reaches its trigger (the ask
for a buy, the bid for a sell) everything is checked again and the form clicked.
A resting limit's stop is checked as soon as it fills.

Every method runs on the page's thread, since Playwright works only there, so any
thread may call them. They wait for each other. `health()` is the exception: it waits
for nothing, so it answers even while a click hangs, and an event listener may call it.
"""

from __future__ import annotations

import functools
import itertools
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Concatenate, Literal, NoReturn

from vestpy.markets import Market
from vestpy.messages import TopOfBook
from vestpy.session import now_ms
from vestpy.trade.account import STOP_LOSS, TAKE_PROFIT, Order, Position
from vestpy.trade.events import (
    Armed,
    CallTimed,
    Confirmed,
    Disarmed,
    Event,
    Halt,
    Note,
    Sent,
    StillArmed,
    Triggered,
    in_listener,
    print_event,
)
from vestpy.trade.feed import LiveFeed
from vestpy.trade.form import OrderForm
from vestpy.trade.health import Health, Reason, assess
from vestpy.trade.page_thread import PageThread
from vestpy.trade.resync import Verdict
from vestpy.trade.rules import (
    Entry,
    Limits,
    Passed,
    Refused,
    Side,
    Ticket,
    reached,
    trading,
    watched,
    worst_loss,
)

# The slowest normal call waits on the feed this many times, each for up to `wait_s`: for an
# entry's order, its fill and its stop, then, when Vest is slow to confirm, to cancel, to close
# and to see no exit left. Health calls a page call stuck at twice that.
SLOWEST_CALL_WAITS = 6
CONFIRM_MS = 2_000  # how long one look at a new tab waits for its figures
FEED_HEARS_S = 0.5  # a tab that goes fails the page's call first, and the feed hears of it a moment later


class Rejected(Exception):
    """Vest refused or cancelled the order, and none of it filled."""


class Halted(Exception):
    """The trader can't explain the account's state and has stopped."""


def _not_from_listener() -> None:
    if in_listener():
        raise RuntimeError("don't call the trader from an event listener: queue the event and act on it from your own thread")


# Work no page is needed for: everything else is refused once the tab is lost, before it can queue
# behind a page call that may never return. `flatten` still drops a waiting stop entry first.
_WITHOUT_THE_TAB = frozenset({"leave", "drop"})


def _on_page[**P, R](method: Callable[Concatenate[Trader, P], R]) -> Callable[Concatenate[Trader, P], R]:
    @functools.wraps(method)
    def on_page(self: Trader, *args: P.args, **kwargs: P.kwargs) -> R:
        _not_from_listener()
        drops = method.__name__ == "flatten" and self._waiting() is not None  # pyright: ignore[reportPrivateUsage]
        if method.__name__ not in _WITHOUT_THE_TAB and not drops:
            self._refuse_if_tab_lost(method.__name__)  # pyright: ignore[reportPrivateUsage]
        queued = now_ms()
        return self.page_thread.run(
            lambda: self._timed(method.__name__, queued, lambda: method(self, *args, **kwargs)),  # pyright: ignore[reportPrivateUsage]
            doing=method.__name__,
        )

    return on_page


class Trader:
    """Made by `connect()`."""

    def __init__(
        self,
        form: OrderForm,
        feed: LiveFeed,
        limits: Limits,
        market: Market,
        *,
        page_thread: PageThread,
        live: bool = False,
        wait_s: float = 5.0,
        emit: Callable[[Event], None] = print_event,
        clock: Callable[[], float] = time.monotonic,
        timing: bool = False,
    ) -> None:
        self._form = form
        self._feed = feed
        self._limits = limits
        self._market = market
        self._trading = trading(market)
        self._live = live
        self._wait_s = wait_s
        self._emit = emit
        self.page_thread = page_thread
        self.halted: str | None = None
        self._numbers = itertools.count(1)
        self._working: Ticket | None = None  # set only on the page's thread; `health` reads it from any
        self._reconnects_seen = 0  # the feed's reconnects the waiting stop entry has been judged against
        self._outcomes: dict[int, Ticket | Exception] = {}
        self._clock = clock
        self._fallbacks: dict[int, float] = {}  # a maker entry's number -> when it goes to market
        self._done = threading.Condition()
        self._left = False
        self._timing = timing
        self._steps: list[tuple[str, int]] | None = None  # the timed call's steps, on the page's thread
        page_thread.idle = self._watch
        page_thread.idle_doing = "the working entry"

    @property
    def working(self) -> Ticket | None:
        """The armed stop entry or resting limit, if any. Takes no lock."""
        return self._working

    def _waiting(self) -> Ticket | None:
        """The stop entry waiting for its trigger, if any. Takes no lock."""
        working = self._working
        return working if working is not None and working.order is None else None

    @property
    def instrument(self) -> Market:
        """The market it trades, as Vest's list gave it."""
        return self._market

    def _halt(self, why: str) -> NoReturn:
        self.halted = self.halted or why
        self._emit(Halt(why))
        working = self._working
        if working is not None and working.order is None:
            self._disarm(working, "halted", Halted(why))
        elif working is not None:
            self._working = None
            self._record_outcome(working, Halted(why))
        with self._done:
            self._done.notify_all()
        raise Halted(why)

    def _refuse_if_stopped(self) -> None:
        if self._left:
            raise Refused("the trader has left")
        if self.halted is not None:
            raise Halted(self.halted)

    def _refuse_if_busy(self) -> None:
        self._refuse_if_stopped()
        if self._working is not None:
            raise Refused(f"an entry is already working: {self._working}")

    def _refuse_if_abandoned(self) -> None:
        """The caller stopped waiting (Ctrl-C), so start nothing it can't hear about."""
        if self.page_thread.abandoned():
            self._clear_form()
            self._emit(Note("the caller stopped waiting, so nothing was sent"))
            raise Refused("the caller stopped waiting, so nothing was sent")

    def _page_says(self) -> str:
        if self._feed.tab_lost:
            return "the tab is gone"
        try:
            return f"page says: {self._form.notices() or 'nothing'}"
        except Exception:
            return "page unreadable"

    # Timing

    def _timed[R](self, call: str, queued_ms: int | None, job: Callable[[], R]) -> R:
        """Run `job`, telling a `CallTimed` with its steps when timing is on. A call made
        inside one already timed is one of its steps."""
        if not self._timing or self._steps is not None:
            return job()
        self._steps, started, outcome = [], now_ms(), "ok"
        try:
            return job()
        except BaseException as e:
            outcome = f"{type(e).__name__}: {e}"
            raise
        finally:
            steps, self._steps = tuple(self._steps or ()), None
            self._emit(CallTimed(call, queued_ms, started, now_ms(), steps, outcome))

    def _mark(self, step: str) -> None:
        if self._steps is not None:
            self._steps.append((step, now_ms()))

    # Checks

    def _wrong_page(self) -> str | None:
        path = self._form.path()
        self._mark("page path read")
        if path not in self._trading.pages:
            return f"the tab is on {path}, not {self._trading.pages[0]}"
        account = self._form.account()
        self._mark("page account read")
        if not account.endswith(self._limits.account):
            return f"the page is on {account!r}, not {self._limits.account!r}"
        dialog = self._form.dialog_open()
        self._mark("pop-up checked")
        if dialog:
            return "a pop-up is open on the page"
        return None

    def _not_flat(self) -> str | None:
        shown = self._form.count("active-positions"), self._form.count("open-orders")
        self._mark("page counts read")
        committed = self._form.committed()
        self._mark("page committed read")
        if shown != (0, 0) or committed != (0, 0):
            return (
                f"the page shows {shown[0]} positions (${committed[0]}) and {shown[1]} orders (${committed[1]});"
                " it must show none"
            )
        busy = self._feed.look(lambda: bool(self._feed.state.open_positions() or self._feed.state.open_orders()))
        self._mark("account feed checked")
        if busy:
            return "the account feed shows an open position or order"
        return None

    def _check_flat(self) -> None:
        if (problem := self._not_flat()) is not None:
            raise Refused(problem)

    def _check_ready(self) -> None:
        problem = self._feed.problem()
        self._mark("feed checked")
        problem = problem or self._wrong_page()
        if problem is not None:
            raise Refused(problem)
        self._check_flat()

    def _check_entry(self, entry: Entry, *, reached_ok: bool = False) -> Decimal:
        """Everything that must hold before an entry; returns its worst loss.

        With `reached_ok`, a stop entry whose trigger has been reached is judged as if sent now.
        """
        self._check_ready()
        book = self._feed.book
        if book is None:
            raise Refused("no bid/ask yet")
        if reached_ok and entry.trigger is not None and reached(entry, book):
            entry = entry.triggered()
        loss = worst_loss(entry, self._market, self._limits, book)
        self._mark("price and rules checked")
        left = self._form.drawdown_left()
        self._mark("drawdown read")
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

    # Entries

    @_on_page
    def market(self, side: Side, size: Decimal, *, sl: Decimal, tp: Decimal | None = None) -> Ticket:
        """All or nothing (FOK), so there is never a part-filled entry."""
        return self._enter(Entry(side, size, sl, tp, None, "FOK"))

    @_on_page
    def limit(
        self,
        side: Side,
        size: Decimal,
        price: Decimal,
        *,
        sl: Decimal,
        tp: Decimal | None = None,
        tif: Literal["ALO", "GTC"] = "ALO",
        keep_part: bool = False,
    ) -> Ticket:
        """ALO (post-only): Vest rejects it rather than let it fill on arrival. GTC: it fills at once
        at `price` or better, or rests there. Then see `wait_filled`.

        A part fill is closed and halts, unless `keep_part`: then the part is kept once its stop is
        active, and the rest of the order is cancelled.
        """
        return self._enter(Entry(side, size, sl, tp, price, tif, keep_part=keep_part))

    @_on_page
    def stop(self, side: Side, size: Decimal, trigger: Decimal, *, sl: Decimal, tp: Decimal | None = None) -> Ticket:
        """At the trigger, send an all-or-nothing (FOK) market order. Then see `wait_filled`, `move` and `drop`.

        Until then the form on the page stays filled, one click from a real order, in a
        dry run too. The ticket's worst loss assumes a fill at the trigger; it is checked
        again with the real price before the click.

        If the page reconnects before then, or its tab closes and comes back, the first fresh
        price once the account is checked decides: past the trigger, the entry is dropped and
        `wait_filled` raises `Passed`; short of it, it stays armed (`StillArmed`). A trigger
        crossed and crossed back while the page was disconnected can't be seen. However long the
        tab is gone, the entry waits: `drop` works without a tab.
        """
        return self._arm(Entry(side, size, sl, tp, None, "FOK", trigger))

    @_on_page
    def stop_limit(
        self,
        side: Side,
        size: Decimal,
        trigger: Decimal,
        limit: Decimal,
        *,
        sl: Decimal,
        tp: Decimal | None = None,
        keep_part: bool = False,
    ) -> Ticket:
        """At the trigger, send a limit (GTC) at `limit`, at or past the trigger.

        It fills at once at `limit` or better, or rests there. A fill of part of the
        size is closed, and halts, unless `keep_part`: then the part is kept once its
        stop is active, and the rest of the order is cancelled.
        """
        return self._arm(Entry(side, size, sl, tp, limit, "GTC", trigger, keep_part=keep_part))

    @_on_page
    def maker_first(
        self, side: Side, size: Decimal, *, sl: Decimal, tp: Decimal | None = None, wait_s: float
    ) -> Ticket:
        """Rest a post-only limit on our side of the mid; if it hasn't filled after `wait_s`, cancel it and
        send the whole size at market (FOK). A part fill by then is kept with its stop, and nothing more is
        sent. If the limit can't rest (the book moved onto it), the market order goes at once. Then see
        `wait_filled`, which reports the limit's ticket or the market one under the same number."""
        if wait_s <= 0:
            raise ValueError("wait_s must be > 0")
        self._refuse_if_busy()
        book = self._feed.book
        if book is None:
            raise Refused("no bid/ask yet")
        limit = Entry(side, size, sl, tp, self._passive_price(side, book), "ALO", keep_part=True)
        try:
            ticket = self._enter(limit)
        except (Refused, Rejected) as e:
            if self.halted is not None:
                raise
            self._emit(Note(f"the maker limit didn't rest ({e}); sending it at market"))
            return self._enter(Entry(side, size, sl, tp, None, "FOK"))
        if self._working is not None and self._working.number == ticket.number:
            self._fallbacks[ticket.number] = self._clock() + wait_s
        return ticket

    def _passive_price(self, side: Side, book: TopOfBook) -> Decimal:
        """The mid rounded away from the other side, and never onto it, so a post-only order rests."""
        tick = Decimal(self._market.book_step)
        bid, ask = Decimal(book.bid), Decimal(book.ask)
        mid = (bid + ask) / 2
        if side == "buy":
            return min((mid / tick).to_integral_value(ROUND_FLOOR) * tick, ask - tick)
        return max((mid / tick).to_integral_value(ROUND_CEILING) * tick, bid + tick)

    def _enter(self, entry: Entry) -> Ticket:
        self._refuse_if_busy()
        self._check_entry(entry)
        ticket = self._fill(entry, next(self._numbers))
        if self._live:
            return self._track(self._send(ticket))
        self._clear_form()
        self._emit(Note(f"dry run, not sent: {ticket}"))
        self._record_outcome(ticket, ticket)
        return ticket

    def _arm(self, entry: Entry) -> Ticket:
        self._refuse_if_busy()
        self._check_entry(entry)
        ticket = self._fill(entry, next(self._numbers))
        self._refuse_if_abandoned()
        self._working = ticket
        self._reconnects_seen = self._feed.resyncs
        self._emit(Armed(ticket))
        return ticket

    def _fill(self, entry: Entry, number: int) -> Ticket:
        """Fill the form, then check the entry and the form again: filling takes a second or two.

        A trigger reached meanwhile is fine: the entry is judged as sent, and fires next.
        """
        try:
            return self._fill_in(entry, number)
        except Exception:
            self._clear_form()
            raise

    def _fill_in(self, entry: Entry, number: int) -> Ticket:
        self._form.fill(entry, self._trading.size_unit)
        self._mark("form filled")
        ticket = Ticket(entry, self._check_entry(entry, reached_ok=True), number)
        self._check_form(entry)
        self._mark("form checked")
        return ticket

    def _clear_form(self) -> None:
        """Empty the size box, so a filled form isn't left one click from an order."""
        if self._feed.tab_lost:  # its page may still be open, when only the link to it went
            self._emit(Note("the tab is gone, so the order form wasn't cleared: if the page is still open, clear it there"))
            return
        try:
            self._form.clear()
        except Exception as e:
            self._emit(Note(f"couldn't clear the form ({type(e).__name__}); clear it on the page"))

    def _send(self, ticket: Ticket) -> Ticket:
        known = self._feed.look(lambda: set(self._feed.state.orders))
        sent = Sent(ticket)
        try:
            self._refuse_if_abandoned()
            self._form.submit(ticket.entry.side)
        except Refused:
            self._clear_form()
            raise
        except Exception as e:
            self._halt(f"the click may have gone through ({type(e).__name__}: {e}); check the page")
        self._mark("clicked")
        self._emit(sent)
        order = self._feed.wait_for(lambda: self._placed(ticket.entry, known), self._wait_s)
        if order is None:
            self._halt(f"no such order appeared within {self._wait_s:g} s of the click; check the page ({self._page_says()})")
        self._mark("order seen")
        confirmed = self._confirm_or_undo(ticket, order)
        self._mark("confirmed")
        return confirmed

    def _placed(self, entry: Entry, known: set[str]) -> Order | None:
        """The entry's own order: one Vest hadn't reported before the click. An earlier order
        sent again, someone else's order, or a different size isn't it."""
        asked = (True, self._market.symbol, entry.side, entry.size, entry.order_type)
        orders = (o for o in self._feed.state.orders.values() if o.order_id not in known)
        return next((o for o in orders if (o.opening, o.symbol, o.side, o.quantity, o.order_type) == asked), None)

    def _confirm_or_undo(self, ticket: Ticket, order: Order) -> Ticket:
        """Believe the entry only once Vest confirms it and its stop. Otherwise undo it and halt."""
        try:
            confirmed = self._await_vest(ticket, order)
        except Rejected:
            raise
        except Exception as e:
            self._emit(Note(f"undoing the entry: {e}"))
            self._attempt(lambda: self._cancel_if_open(order.order_id))
            self._attempt(lambda: self._close_if_open(order.position_id))
            self._halt(f"{e}; check the page")
        self._emit(Confirmed(confirmed))
        return confirmed

    def _await_vest(self, ticket: Ticket, order: Order) -> Ticket:
        """Wait until Vest has finished with the entry's order (a limit's may also rest in the book)
        and holds its stop. Rejected if it never filled; RuntimeError for anything else."""
        state, entry = self._feed.state, ticket.entry

        def final(o: Order) -> bool:
            return o.ended or (entry.price is not None and o.accepted)

        def finished() -> Order | None:
            now = state.orders[order.order_id]
            return now if final(now) else None

        self._feed.wait_for(finished, self._wait_s)
        order = self._feed.look(lambda: state.orders[order.order_id])
        if order.never_filled and not order.executed:
            raise Rejected(f"{order.status} ({self._page_says()})")
        if entry.keep_part and 0 < order.executed < entry.size:
            order = self._cancel_rest(order)
        kept = entry.keep_part and order.ended and order.executed > 0
        if not final(order) or (order.executed != entry.size and not order.resting and not kept):
            raise RuntimeError(f"the entry is {order.status} with {order.executed} of {entry.size} filled")
        if self._feed.wait_for(lambda: self._protected(order, entry) or None, self._wait_s) is None:
            raise RuntimeError(f"the entry is {order.status}, but its stop isn't confirmed")
        position = self._feed.look(lambda: state.positions.get(order.position_id))
        return replace(ticket, order=order, position=position)

    def _cancel_rest(self, order: Order) -> Order:
        """Cancel what is left of a part-filled entry still in the book. Returns it ended."""
        if order.ended:
            return order

        def ended() -> Order | None:
            now = self._feed.state.orders.get(order.order_id)
            return now if now is not None and now.ended else None

        done = self._press("cancel the rest of a part-filled entry", lambda: self._form.press_cancel(order.order_id), ended)
        if done is None:
            raise RuntimeError("the rest of a part-filled entry wasn't cancelled")
        self._emit(Note(f"kept {done.executed} of {done.quantity}; the rest was cancelled"))
        return done

    def _protected(self, order: Order, entry: Entry) -> bool:
        """Vest holds the entry's stop (and target) at market: active, or set to activate while it rests."""
        position = self._feed.state.positions.get(order.position_id)
        if position is not None and position.closed:
            return position.closed_by_exit
        wanted = {(STOP_LOSS, entry.sl)}
        if entry.tp is not None:
            wanted.add((TAKE_PROFIT, entry.tp))
        exits = self._feed.state.exits_of(order.position_id)
        held = {(e.kind, e.trigger) for e in exits if e.at_market and (e.active or (order.resting and e.pending))}
        return wanted <= held

    # The working entry

    @_on_page
    def move(self, ticket: Ticket, *, sl: Decimal, tp: Decimal | None = None) -> Ticket:
        """New stop and target for a stop entry still waiting. Levels that break a rule leave
        the old ones armed; a form that fails disarms it."""
        self._refuse_if_stopped()
        armed = self._armed(ticket)
        entry = replace(armed.entry, sl=sl, tp=tp)
        self._check_entry(entry, reached_ok=True)
        try:
            moved = self._fill(entry, armed.number)
            self._refuse_if_abandoned()
        except Exception as e:
            self._disarm(armed, f"couldn't move it: {e}")
            raise
        self._working = moved
        self._emit(Armed(moved))
        return moved

    @_on_page
    def drop(self, ticket: Ticket) -> None:
        """Drop an entry that hasn't filled: disarm it while it waits, cancel its order once it rests on Vest."""
        working = self._working
        if working is None or working.number != ticket.number:
            raise Refused(f"#{ticket.number} isn't working: it has filled or ended")
        if working.order is None:
            self._disarm(working, "dropped")
        else:
            self.cancel(working.order.order_id)

    def _armed(self, ticket: Ticket) -> Ticket:
        armed = self._working
        if armed is None or armed.number != ticket.number or armed.order is not None:
            raise Refused(f"#{ticket.number} isn't waiting for its trigger")
        return armed

    def _disarm(self, ticket: Ticket, why: str, outcome: Exception | None = None) -> None:
        self._working = None
        self._clear_form()
        self._emit(Disarmed(ticket, why))
        self._record_outcome(ticket, outcome or Refused(f"disarmed: {why}"))

    def wait_filled(self, ticket: Ticket, timeout_s: float) -> Ticket | None:
        """Wait for a stop entry or a resting limit to fill, with its stop active.

        None if it is still waiting at the timeout. Otherwise raises what ended it:
        Refused (disarmed, or refused at the trigger), Rejected or Halted. A dry run
        returns its ticket, with no order, once it would have been sent.
        """
        _not_from_listener()
        with self._done:
            self._done.wait_for(lambda: ticket.number in self._outcomes or self.halted is not None or self._left, timeout_s)
            outcome = self._outcomes.get(ticket.number)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is None and self.halted is not None:
            raise Halted(self.halted)
        if outcome is None and self._left:
            raise RuntimeError(f"the trader left before #{ticket.number} ended")
        return outcome

    def _record_outcome(self, ticket: Ticket, outcome: Ticket | Exception) -> None:
        with self._done:
            self._outcomes[ticket.number] = outcome
            self._done.notify_all()

    def _track(self, ticket: Ticket) -> Ticket:
        """A resting order is watched until it fills. Anything else is done."""
        if ticket.order is not None and ticket.order.resting:
            self._working = ticket
        else:
            self._record_outcome(ticket, ticket)
        return ticket

    def _watch(self) -> None:
        """Between calls, on the page's thread: confirm the page's account for a reconnect, send a stop
        entry at its trigger, confirm a resting limit's fill."""
        if (pending := self._feed.pending) is not None:
            self._confirm_account(pending)
        ticket = self._working
        if ticket is None or self.halted is not None or self._left:
            return
        try:
            if ticket.order is None:
                self._watch_trigger(ticket)
            else:
                self._watch_fill(ticket)
        except (Halted, Refused, Rejected):
            pass  # reported and settled where it happened
        except Exception as e:
            try:
                self._halt(f"{type(e).__name__} while watching #{ticket.number}: {e}; check the page")
            except Halted:
                pass

    def _confirm_account(self, pending: Verdict) -> None:
        """A reconnect may close or take in positions only if the page still shows this trader's account,
        and a new tab counts only once it shows the account's figures: until then it can look flat."""
        try:
            if self._feed.new_tab:
                self._form.wait_loaded(CONFIRM_MS)
            shown = self._form.account()
        except Exception:
            return  # unreadable for now: the next turn looks again
        if shown.endswith(self._limits.account):
            self._feed.account_confirmed(pending)
        else:
            self._feed.account_refused(
                f"after the reconnect the page shows {shown!r}, not {self._limits.account!r}: what it reloaded may be another account's"
            )

    def _watch_trigger(self, armed: Ticket) -> None:
        if self._feed.broken is not None:
            self._disarm(armed, self._feed.broken)
            return
        book = self._feed.look(lambda: None if self._feed.problem() else self._feed.book)
        if book is None:
            return  # an old price never triggers, and none is fresh while the page reconnects
        if (resyncs := self._feed.resyncs) != self._reconnects_seen:
            if (kept := self._after_reconnect(armed, book)) is None:
                return
            self._reconnects_seen, armed = resyncs, kept
        if not reached(armed.entry, book):
            return
        self._working = None
        self._timed(f"trigger #{armed.number}", None, lambda: self._fire(armed, book))

    def _fire(self, armed: Ticket, book: TopOfBook) -> None:
        """Send a stop entry whose trigger `book` has reached."""
        self._emit(Triggered(armed, str(watched(armed.entry, book))))
        entry = armed.entry.triggered()
        try:
            ticket = replace(armed, worst_loss=self._check_entry(entry))
            self._check_form(entry)
            self._mark("form checked")
        except Exception as e:  # nothing was sent
            self._disarm(armed, f"refused at the trigger: {e}")
            return
        if not self._live:
            self._clear_form()
            self._emit(Note(f"dry run, not sent: {ticket}"))
            self._record_outcome(ticket, ticket)
            return
        try:
            self._track(self._send(ticket))
        except Refused as e:  # nothing was sent
            self._emit(Disarmed(ticket, f"the page refused the click: {e}"))
            self._record_outcome(ticket, e)
        except Exception as e:
            self._record_outcome(ticket, e)
            raise

    def _after_reconnect(self, armed: Ticket, book: TopOfBook) -> Ticket | None:
        """Judge the armed entry on the first fresh price after a reconnect (see `stop`), filling
        its form again if the page lost it. None if it was dropped, or if the price went quiet or the
        tab went again meanwhile: then it stays armed, to be judged again on the next fresh price."""
        price = watched(armed.entry, book)
        if reached(armed.entry, book):
            why = f"the price passed its trigger while the page was disconnected: {price} now, trigger {armed.entry.trigger}"
            self._disarm(armed, why, Passed(f"disarmed: {why}"))
            return None
        try:
            self._check_form(armed.entry)
        except Exception:
            try:
                armed = self._fill_in(armed.entry, armed.number)
            except Exception as e:
                if self._feed.wait_for(self._feed.problem, FEED_HEARS_S) is not None:
                    return None
                self._disarm(armed, f"its form couldn't be filled again after the reconnect ({type(e).__name__}: {e})")
                return None
            self._working = armed
        self._emit(StillArmed(armed, str(price)))
        return armed

    def _watch_fill(self, ticket: Ticket) -> None:
        order_id = ticket.order.order_id if ticket.order else ""
        if (problem := self._feed.account_problem()) is not None:  # a fill would go unseen
            self._halt(f"{problem}, and a limit order is out there; check the page")
        order = self._feed.look(lambda: self._feed.state.orders[order_id])
        if order.resting:
            due = self._fallbacks.get(ticket.number)
            if due is not None and self._clock() >= due:
                self._fall_back(ticket, order)
            return
        self._fallbacks.pop(ticket.number, None)
        self._working = None
        try:
            self._track(self._confirm_or_undo(ticket, order))
        except Exception as e:
            self._record_outcome(ticket, e)
            raise

    def _fall_back(self, ticket: Ticket, order: Order) -> None:
        """A maker entry's time is up: cancel its limit, then send the whole size at market under its number."""
        self._fallbacks.pop(ticket.number, None)

        def ended() -> Order | None:
            now = self._feed.state.orders.get(order.order_id)
            return now if now is not None and now.ended else None

        done = self._press("cancel the unfilled maker limit", lambda: self._form.press_cancel(order.order_id), ended)
        self._working = None
        if done is not None and done.executed:
            self._track(self._confirm_or_undo(ticket, done))
            return
        e = ticket.entry
        self._emit(Note(f"#{ticket.number}'s maker limit didn't fill in time; sending it at market"))
        try:
            market = self._fill(Entry(e.side, e.size, e.sl, e.tp, None, "FOK"), ticket.number)
            self._track(self._send(market))
        except Refused as refused:
            self._emit(Disarmed(ticket, f"the market order was refused: {refused}"))
            self._record_outcome(ticket, refused)
        except Exception as error:
            self._record_outcome(ticket, error)
            raise

    @_on_page
    def target_limit(self, position_id: str, price: Decimal) -> Order | None:
        """Rest a reduce-only limit (GTC) at `price` for the whole of an open position: a take-profit that waits
        in the book. Vest's own stop and target stay as they are. Returns Vest's order, resting or filled; None
        in a dry run."""
        self._refuse_if_stopped()
        self._refuse_if_reconnecting("place a take-profit limit")
        position = self._feed.look(lambda: self._feed.state.positions.get(position_id))
        if position is None or not position.open:
            raise Refused(f"position {position_id} isn't open")
        tick = Decimal(self._market.book_step)
        if price <= 0 or price % tick:
            raise Refused(f"price {price} isn't a positive multiple of {tick}")
        if (problem := self._feed.problem() or self._wrong_page()) is not None:
            raise Refused(problem)
        side: Side = "sell" if position.side == "long" else "buy"
        size = position.quantity
        try:
            self._form.fill_exit(size, price, self._trading.size_unit)
        except Exception:
            self._clear_form()
            raise
        if not self._live:
            self._clear_form()
            self._emit(Note(f"dry run, not sent: reduce-only {side} {size} limit at {price}"))
            return None
        known = self._feed.look(lambda: set(self._feed.state.orders))
        try:
            self._refuse_if_abandoned()
            self._form.submit(side)
        except Refused:
            self._clear_form()
            raise
        except Exception as e:
            self._halt(f"the click may have gone through ({type(e).__name__}: {e}); check the page")
        asked = (False, self._market.symbol, side, size, "limit", price)

        def settled() -> Order | None:
            for o in self._feed.state.orders.values():
                if o.order_id not in known and (o.opening, o.symbol, o.side, o.quantity, o.order_type, o.price) == asked:
                    return o if o.accepted or o.ended else None
            return None

        order = self._feed.wait_for(settled, self._wait_s)
        if order is None:
            self._halt(f"no take-profit limit appeared within {self._wait_s:g} s of the click; check the page ({self._page_says()})")
        if order.never_filled and not order.executed:
            raise Rejected(f"{order.status} ({self._page_says()})")
        self._emit(Note(f"take-profit limit {order.order_id}: {side} {size} at {price}, {order.status}"))
        return order

    # Exits

    @_on_page
    def cancel(self, order_id: str) -> Order | None:
        """Cancel a resting order. If any of an entry filled first, that position is closed too, unless the
        order is the working entry's and it keeps a part fill: then what filled is kept, with its stop. What an
        exit order filled first stays filled, and an exit order that has already ended is left alone."""

        def ended() -> Order | None:
            order = self._feed.state.orders.get(order_id)
            return order if order is not None and order.ended else None

        self._refuse_if_tab_lost("cancel the order")
        known = self._feed.look(lambda: self._feed.state.orders.get(order_id))
        if known is not None and known.ended and not known.opening:
            return known
        order = self._press("cancel the order", lambda: self._form.press_cancel(order_id), ended)
        working = self._working
        if order is not None and order.executed and order.opening:
            if working is not None and working.order is not None and working.order.order_id == order_id:
                if working.entry.keep_part and self._feed.wait_for(lambda: self._protected(order, working.entry) or None, self._wait_s):
                    self._keep(working, order)
                    return order
            self._close_if_open(order.position_id)
            self._halt(f"{order.executed} filled before the cancel, and was closed")
        if order is not None and working is not None and working.order is not None and working.order.order_id == order_id:
            self._working = None
            self._record_outcome(working, Rejected("cancelled"))
        return order

    def _keep(self, working: Ticket, order: Order) -> None:
        self._working = None
        position = self._feed.look(lambda: self._feed.state.positions.get(order.position_id))
        kept = replace(working, order=order, position=position)
        self._emit(Note(f"kept {order.executed} of {order.quantity} that filled before the cancel"))
        self._emit(Confirmed(kept))
        self._record_outcome(kept, kept)

    @_on_page
    def close(self, position_id: str) -> Position | None:
        """Close a position at market. Works when halted, and checks no stop is left behind."""
        self._refuse_if_tab_lost("close the position")
        state = self._feed.state

        def closed() -> Position | None:
            position = state.positions.get(position_id)
            return position if position is not None and position.closed else None

        def no_exits() -> bool | None:
            return all(e.gone for e in state.exits_of(position_id)) or None

        known = self._feed.look(lambda: state.positions.get(position_id))
        size = known.quantity if known is not None and known.quantity else None  # unknown if opened before we connected
        position = self._press("close the position", lambda: self._form.press_close(position_id, size), closed)
        if position is None:
            return None
        if self._feed.wait_for(no_exits, self._wait_s) is None:
            self._halt("the position closed but a stop or target is still there; check the page")
        return position

    def _press[T](self, doing: str, press: Callable[[], None], done: Callable[[], T | None]) -> T | None:
        """Press one button and wait for the feed to show it worked; anything else halts."""
        if not self._live:
            self._emit(Note(f"dry run, didn't {doing}"))
            return None
        self._refuse_if_tab_lost(doing)
        self._refuse_if_reconnecting(doing)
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

    def _refuse_if_tab_lost(self, doing: str) -> None:
        """A page object whose tab is gone can't be trusted to fail fast, and nothing it did could be confirmed."""
        if self._feed.tab_lost:
            again = "" if self._feed.broken is not None else ", or again once vestpy has the tab back"
            raise Refused(f"the tab is gone, so nothing was done there; {doing} on the Vest page by hand{again}")

    def _refuse_if_reconnecting(self, doing: str) -> None:
        """Nothing done while the page reconnects could be confirmed."""
        if self._feed.reconnecting:
            raise Refused(f"the page is reconnecting its account socket, so nothing was done there; {doing} once it's back")

    def _cancel_if_open(self, order_id: str) -> None:
        if not self._feed.look(lambda: self._feed.state.orders[order_id].ended):
            self.cancel(order_id)

    def _close_if_open(self, position_id: str) -> None:
        def is_open() -> bool:
            state = self._feed.state
            position = state.positions.get(position_id)
            filled = any(o.executed for o in state.orders.values() if o.position_id == position_id)
            return filled and (position is None or not position.closed)

        if self._feed.look(is_open):
            self.close(position_id)

    def _attempt(self, act: Callable[[], object]) -> None:
        """Do `act` and carry on whatever happens. A halt has told why already; anything else is noted."""
        try:
            act()
        except Halted:
            pass
        except Exception as e:
            self._emit(Note(f"that didn't work ({type(e).__name__}: {e})"))

    @_on_page
    def flatten(self) -> None:
        """Drop a waiting stop entry, cancel every order we know of, close every position the page shows, then check.
        While the tab is gone or the page reconnects, the entry is dropped all the same and the rest is refused."""
        if (waiting := self._waiting()) is not None:
            self._disarm(waiting, "flattening")
        self._refuse_if_tab_lost("flatten")
        self._refuse_if_reconnecting("flatten")
        for order in self._feed.look(self._feed.state.open_orders):
            self._attempt(lambda o=order: self.cancel(o.order_id))
        for position_id in self._form.position_ids():
            self._attempt(lambda p=position_id: self.close(p))
        if self._live:
            try:  # Vest reports the close before the page redraws, so give the page a moment
                problem = None if self._form.until(lambda: self._not_flat() is None) else self._not_flat()
            except Refused as e:
                problem = str(e)
            if problem is not None:
                self._halt(f"not flat: {problem}")

    @_on_page
    def leave(self) -> None:
        """Take no more entries. A waiting stop entry is dropped; a resting order stays on Vest with its stop, unwatched."""
        self._left = True
        working, self._working = self._working, None
        if working is not None and working.order is None:
            self._disarm(working, "the trader left")
        elif working is not None:
            self._emit(Note(f"left on Vest, with its stop, unwatched: {working}"))
        with self._done:
            self._done.notify_all()

    @_on_page
    def set_leverage(self, value: int) -> None:
        self._refuse_if_busy()
        if value > self._limits.max_leverage:
            raise Refused(f"{value}x is over the limit of {self._limits.max_leverage}x")
        self._check_ready()
        if not self._live:
            self._emit(Note(f"dry run, leverage stays {self._form.leverage()}x"))
            return
        try:
            self._form.set_leverage(value)
        except Refused:
            raise
        except Exception as e:
            self._halt(f"changing leverage failed ({type(e).__name__}: {e}); check the page")

    # Health

    def health(self) -> Health:
        """Whether the trader could act right now, and if not, why: see `vestpy.trade.health`.

        Reads values kept up to date for it, without a lock, so any thread may call it at any
        moment, an event listener included. A price stream's reasons are kept apart, in `prices`.
        """
        vitals = self._feed.vitals()
        stopped: list[Reason] = []
        if self._left:
            stopped.append(Reason("left", "the trader has left"))
        if (halted := self.halted) is not None:
            stopped.append(Reason("halted", f"halted: {halted}"))
        if not self.page_thread.running():  # nothing else would show it: calls just fail
            stopped.append(Reason("page_stopped", "the page's thread isn't running"))
        return assess(
            [*stopped, *vitals.reasons()],
            working=self._working,
            book_age_s=vitals.book_age_s,
            account_quiet_s=vitals.account_quiet_s,
            busy=self.page_thread.busy(),
            busy_after_s=2 * SLOWEST_CALL_WAITS * self._wait_s,
            prices=vitals.prices,
        )

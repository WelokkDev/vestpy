"""Whether vestpy could act right now: `Trader.health()`.

Three states, by who has to act:

- ready: nothing is in the way.
- waiting: it should clear by itself. The tab gone for up to TAB_BACK_S while vestpy finds it
  again; no bid/ask yet, or one older than BOOK_MAX_AGE_S; the
  account socket not open yet, silent for over QUIET_AFTER_S, or being reconnected by the page
  for up to RECONNECT_S (all in `vestpy.trade.feed`);
  or the page's thread on one call for twice as long as the slowest normal call can take
  (SLOWEST_CALL_WAITS in `vestpy.trade.trader`: an entry Vest is slow to confirm, then its undo).
- broken: it needs you. The tab still gone after TAB_BACK_S (this one clears if the tab comes
  back), the feed broke (the page didn't reconnect in time, the account didn't match after it
  did, or a message it can't read), the page dropped the bid/ask (it left the trade
  page), the page's thread stopped (nothing is watched or clicked any more), the trader
  halted, or it has left.

A price stream's reasons are kept apart, in `prices` (`prices_state`), so they never hide the
trader's.

Each reason has a code for programs and words for people. Health keeps only the reasons
for its state: once it is broken, an old price is beside the point.

It reads values the feed, the trader and the page's thread keep up to date for it, and
takes no lock, so it answers at once from any thread, the event listener's included, even
while a click hangs. It doesn't look at the page itself (the account shown, an open
pop-up): that needs the page's thread, and would slow the trigger watch. Those are checked
before every action instead.

`HealthWatch` (`vestpy.trade.health_watch`) emits HealthChanged when health changes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from vestpy.trade.rules import Ticket

State = Literal["ready", "waiting", "broken"]
Code = Literal[
    "tab_lost",  # waiting: the tab closed, crashed or left Vest, and vestpy is finding it again
    "no_account",  # waiting: the account socket hasn't opened yet
    "account_quiet",  # waiting: it has said nothing for over QUIET_AFTER_S
    "reconnecting",  # waiting: the page lost its account socket, or is checking the account after getting it back
    "no_book",  # waiting: no bid/ask yet
    "book_stale",  # waiting: the bid/ask is older than BOOK_MAX_AGE_S
    "page_busy",  # waiting: the page's thread has been on one call for longer than a normal call takes
    "tab_gone",  # broken: the tab is still gone after TAB_BACK_S; vestpy carries on if it comes back
    "feed_broken",  # broken: the feed can't be trusted again
    "book_off",  # broken: the page unsubscribed the bid/ask, as it does when it leaves the trade page
    "page_stopped",  # broken: the page's thread isn't running, so nothing is watched or clicked
    "halted",  # broken: the trader couldn't explain the account's state, and stopped
    "left",  # broken: the trader has left
    # the price stream's
    "trades_off",  # waiting: the page unsubscribed trades; vestpy clicks its Trades tab
    "no_trades",  # waiting: no trades heard yet
    "no_chart",  # waiting: no candles from the chart on the interval asked for
    "filling",  # waiting: chart candles were missed; the ones after wait for the chart to load them again
    "chart_interval",  # broken: the chart shows another interval; set it on the page
    "prices_broken",  # broken: a price message vestpy can't read
    "chart_broken",  # broken: the chart's candles beside the prices stopped; the prices go on
]

BROKEN: frozenset[Code] = frozenset(
    {"tab_gone", "feed_broken", "book_off", "page_stopped", "halted", "left", "chart_interval", "prices_broken", "chart_broken"}
)


@dataclass(frozen=True, slots=True)
class Reason:
    code: Code
    words: str

    @property
    def state(self) -> State:
        return "broken" if self.code in BROKEN else "waiting"

    def __str__(self) -> str:
        return self.words


@dataclass(frozen=True, slots=True)
class Health:
    """A snapshot. The numbers are None until there is something to measure."""

    state: State
    reasons: tuple[Reason, ...]  # why it is in this state, worst first; empty when ready
    working: Ticket | None  # the stop entry waiting for its trigger, or the limit resting on Vest
    book_age_s: float | None  # since the last bid/ask
    account_quiet_s: float | None  # since the account socket last spoke
    doing: str | None  # the call the page's thread is on, if any
    busy_s: float | None  # and for how long
    prices: tuple[Reason, ...] = ()  # the price stream's, worst first; never in `state`

    @property
    def prices_state(self) -> State:
        """"ready" when there is no stream, too."""
        return _worst(list(self.prices))[0]

    @property
    def prices_codes(self) -> tuple[Code, ...]:
        return tuple(r.code for r in self.prices)

    @property
    def why(self) -> str:
        """The reasons in words; empty when ready."""
        return "; ".join(r.words for r in self.reasons)

    @property
    def codes(self) -> tuple[Code, ...]:
        return tuple(r.code for r in self.reasons)

    def __str__(self) -> str:
        text = f"{self.state} ({self.why})" if self.reasons else self.state
        if (working := self.working) is not None:
            text += f"; {'armed' if working.order is None else 'resting'}: {working}"
        if self.prices and not set(self.prices) <= set(self.reasons):  # under `watch` they're in both
            text += f"; prices {self.prices_state} ({'; '.join(r.words for r in self.prices)})"
        return text


def _worst(reasons: list[Reason]) -> tuple[State, tuple[Reason, ...]]:
    """The worst state among `reasons`, and only the reasons for it."""
    state: State = "broken" if any(r.state == "broken" for r in reasons) else "waiting" if reasons else "ready"
    return state, tuple(r for r in reasons if r.state == state)


def assess(
    reasons: list[Reason],
    *,
    working: Ticket | None,
    book_age_s: float | None,
    account_quiet_s: float | None,
    busy: tuple[str, float] | None,
    busy_after_s: float,
    prices: list[Reason] | tuple[Reason, ...] = (),
) -> Health:
    """The worst state among `reasons`, with only the reasons for it. A page call running
    over `busy_after_s` is one more. `prices` are judged on their own."""
    if busy is not None and busy[1] > busy_after_s:
        reasons = [*reasons, Reason("page_busy", f"the page has been busy with {busy[0]} for {busy[1]:.0f} s")]
    state, kept = _worst(reasons)
    return Health(
        state=state,
        reasons=kept,
        working=working,
        book_age_s=book_age_s,
        account_quiet_s=account_quiet_s,
        doing=None if busy is None else busy[0],
        busy_s=None if busy is None else busy[1],
        prices=_worst(list(prices))[1],
    )

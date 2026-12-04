"""Whether vestpy could act right now: `Trader.health()`.

Three states, by who has to act:

- ready: nothing is in the way.
- waiting: it should clear by itself. No bid/ask yet, or one older than BOOK_MAX_AGE_S; the
  account socket not open yet, or silent for over QUIET_AFTER_S (both in `vestpy.trade.feed`);
  or the page's thread on one call for twice as long as the slowest normal call can take
  (SLOWEST_CALL_WAITS in `vestpy.trade.trader`: an entry Vest is slow to confirm, then its undo).
- broken: it needs you. The feed broke (its socket closed, the tab went, the page
  reconnected, or a message it can't read), the page's thread stopped (nothing is
  watched or clicked any more), the trader halted, or it has left.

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
    "no_account",  # waiting: the account socket hasn't opened yet
    "account_quiet",  # waiting: it has said nothing for over QUIET_AFTER_S
    "no_book",  # waiting: no bid/ask yet
    "book_stale",  # waiting: the bid/ask is older than BOOK_MAX_AGE_S
    "page_busy",  # waiting: the page's thread has been on one call for longer than a normal call takes
    "feed_broken",  # broken: the feed can't be trusted again
    "page_stopped",  # broken: the page's thread isn't running, so nothing is watched or clicked
    "halted",  # broken: the trader couldn't explain the account's state, and stopped
    "left",  # broken: the trader has left
]

BROKEN: frozenset[Code] = frozenset({"feed_broken", "page_stopped", "halted", "left"})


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
        return text


def assess(
    reasons: list[Reason],
    *,
    working: Ticket | None,
    book_age_s: float | None,
    account_quiet_s: float | None,
    busy: tuple[str, float] | None,
    busy_after_s: float,
) -> Health:
    """The worst state among `reasons`, with only the reasons for it. A page call running
    over `busy_after_s` is one more."""
    if busy is not None and busy[1] > busy_after_s:
        reasons = [*reasons, Reason("page_busy", f"the page has been busy with {busy[0]} for {busy[1]:.0f} s")]
    state: State = "broken" if any(r.state == "broken" for r in reasons) else "waiting" if reasons else "ready"
    return Health(
        state=state,
        reasons=tuple(r for r in reasons if r.state == state),
        working=working,
        book_age_s=book_age_s,
        account_quiet_s=account_quiet_s,
        doing=None if busy is None else busy[0],
        busy_s=None if busy is None else busy[1],
    )

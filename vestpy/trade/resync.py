"""After the page reconnects its account socket: what Vest lists now, against what the feed knew.

Messages sent while the socket was down are lost, and Vest doesn't send them again. The page
reloads the account's open positions (`/v3/positions/opened`, each with its stop and target)
and resting orders (`/v3/positions/opened-orders`) as soon as it is back, and the feed reads
those reloads back from Chrome. Ids are the ones Vest's messages use; the words differ
(a stop waiting to trigger is ACTIVATED in a message and "awaiting" here).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from decimal import Decimal

from vestpy.fields import UnexpectedShape, decimal, obj, objects, text
from vestpy.trade.account import STOP_LOSS, TAKE_PROFIT, AccountState, Exit, Position

POSITIONS = "/v3/positions/opened"
RESTING = "/v3/positions/opened-orders"
WAITING = "awaiting"  # a listed stop or target that hasn't triggered
GONE = "closed while the page was disconnected"


@dataclass(frozen=True, slots=True)
class Listed:
    """An open position as Vest lists it, in the feed's terms."""

    position: Position
    exits: tuple[Exit, ...]
    waiting: bool  # every stop and target listed is still waiting to trigger
    account_id: str


def listed_positions(body: str) -> list[Listed]:
    d = obj(_json(body), "the positions reload")
    if "positions" not in d:
        raise UnexpectedShape("the positions reload has no positions field")
    if d["positions"] is None:
        return []
    return [_listed(p) for p in objects(d, "positions")]


def resting_orders(body: str) -> int:
    d = obj(_json(body), "the orders reload")
    if "orders" not in d:
        raise UnexpectedShape("the orders reload has no orders field")
    if d["orders"] is None:
        return 0
    return len(objects(d, "orders"))


def _json(body: str) -> object:
    try:
        return json.loads(body)
    except ValueError:
        raise UnexpectedShape("a reload isn't JSON") from None


def _listed(p: dict[str, object]) -> Listed:
    position_id = text(p, "positionId")
    exits = [
        (kind, e)
        for kind, key in ((STOP_LOSS, "stopLosses"), (TAKE_PROFIT, "takeProfits"))
        for e in ([] if p.get(key) is None else objects(p, key))
    ]
    return Listed(
        position=Position(
            position_id=position_id,
            symbol=text(p, "symbol"),
            side=text(p, "side"),
            quantity=decimal(p, "quantity"),
            open_price=decimal(p, "openPrice"),
            close_price=Decimal(0),
            pnl=decimal(p, "pnl"),
            fee=decimal(p, "fee"),
            status="opened",
            close_reason=None,
        ),
        exits=tuple(
            Exit(text(e, "id"), position_id, kind, "ACTIVATED", text(e, "executionType"), decimal(e, "triggerPrice"))
            for kind, e in exits
        ),
        waiting=all(text(e, "status") == WAITING for _, e in exits),
        account_id=text(p, "accountId"),
    )


@dataclass(frozen=True, slots=True)
class Verdict:
    gone: tuple[Position, ...]  # open to the feed, not listed: closed while disconnected
    found: tuple[Listed, ...]  # listed, never seen by the feed: opened before it connected, or while disconnected
    wrong: tuple[str, ...]  # what doesn't add up: the feed can't carry on

    @property
    def same(self) -> bool:
        return not (self.gone or self.found or self.wrong)

    def key(self) -> object:
        """What two checks must share to be the same difference: never P&L or fees, which can move."""
        found = frozenset(
            (e.position.position_id, e.account_id, e.position.side, e.position.quantity, e.waiting,
             frozenset((x.exit_id, x.kind, x.trigger) for x in e.exits))
            for e in self.found
        )
        return frozenset(p.position_id for p in self.gone), found, frozenset(self.wrong)


def check(state: AccountState, listed: list[Listed], resting: int) -> Verdict:
    by_id = {entry.position.position_id: entry for entry in listed}
    open_now = {p.position_id: p for p in state.open_positions()}
    wrong: list[str] = []
    if state.account_id is not None and any(e.account_id != state.account_id for e in listed):
        wrong.append("Vest's reload lists another account's positions")
    if resting or state.open_orders():
        wrong.append("an order rests on Vest, and vestpy can't check one after a reconnect yet")
    for position_id, entry in by_id.items():
        known = state.positions.get(position_id)
        if known is None:
            continue
        if known.position_id not in open_now:
            wrong.append(f"Vest lists position {position_id} as open, but vestpy saw it close")
            continue
        p = entry.position
        if (p.side, p.quantity) != (known.side, known.quantity):
            wrong.append(f"position {position_id} is {p.side} {p.quantity} on Vest, {known.side} {known.quantity} to vestpy")
        held = {(e.exit_id, e.kind, e.trigger) for e in state.exits_of(position_id) if e.active}
        if not entry.waiting or {(e.exit_id, e.kind, e.trigger) for e in entry.exits} != held:
            wrong.append(f"position {position_id}'s stop or target isn't what vestpy saw confirmed")
    return Verdict(
        gone=tuple(p for position_id, p in open_now.items() if position_id not in by_id),
        found=tuple(entry for position_id, entry in by_id.items() if position_id not in state.positions),
        wrong=tuple(wrong),
    )


def settle(state: AccountState, verdict: Verdict) -> None:
    """Make the feed's state what Vest lists: positions gone are closed, positions found are open."""
    for p in verdict.gone:
        state.positions[p.position_id] = replace(p, status="closed", close_reason=GONE)
    for entry in verdict.found:
        state.positions[entry.position.position_id] = entry.position
        state.exits.update({e.exit_id: e for e in entry.exits})

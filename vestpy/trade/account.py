"""The account messages on Vest's private socket (`account_state`), parsed strictly.

Formats are as captured 2026-12-01. A message that doesn't fit raises UnexpectedShape.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal

from vestpy.fields import UnexpectedShape, decimal, obj, objects, opt_decimal, opt_text, text

CHANNEL = "account_state"


@dataclass(frozen=True, slots=True)
class Order:
    order_id: str
    position_id: str
    symbol: str
    order_type: str
    side: str
    quantity: Decimal
    executed: Decimal
    price: Decimal
    status: str
    purpose: str  # POSITION_ORDER_TYPE_OPEN, _REDUCE or _CLOSE
    fill_price: Decimal | None
    fee: Decimal
    close_reason: str | None


@dataclass(frozen=True, slots=True)
class Position:
    position_id: str
    symbol: str
    side: str
    quantity: Decimal
    open_price: Decimal
    close_price: Decimal
    pnl: Decimal
    fee: Decimal
    status: str
    close_reason: str | None


@dataclass(frozen=True, slots=True)
class Exit:
    """A stop loss or take profit held by Vest (an `order_intent`)."""

    exit_id: str
    position_id: str
    kind: str
    event: str  # CREATED, ACTIVATED, TRIGGERED, COMPLETED or CANCELED
    execution: str
    trigger: Decimal


@dataclass(frozen=True, slots=True)
class AccountUpdate:
    account_id: str
    orders: tuple[Order, ...]
    positions: tuple[Position, ...]
    exits: tuple[Exit, ...]
    balance: Decimal | None


def parse_account(msg: Mapping[str, object]) -> AccountUpdate:
    d = obj(msg.get("data"), "account_state")
    balance = d.get("final_balance")
    return AccountUpdate(
        account_id=text(d, "account_id"),
        orders=tuple(_order(o) for o in objects(d, "orders")),
        positions=tuple(_position(p) for p in objects(d, "positions")),
        exits=tuple(_exit(i) for i in objects(d, "order_intents")),
        balance=None if balance is None else decimal(obj(balance, "final_balance"), "amount"),
    )


def _order(o: dict[str, object]) -> Order:
    return Order(
        order_id=text(o, "order_id"),
        position_id=text(o, "position_id"),
        symbol=text(o, "symbol"),
        order_type=text(o, "order_type"),
        side=text(o, "side"),
        quantity=decimal(o, "quantity"),
        executed=decimal(o, "executed_quantity"),
        price=decimal(o, "price"),
        status=text(o, "status"),
        purpose=text(o, "position_order_type"),
        fill_price=opt_decimal(o, "execution_price"),
        fee=decimal(o, "fee"),
        close_reason=opt_text(o, "close_reason"),
    )


def _position(p: dict[str, object]) -> Position:
    return Position(
        position_id=text(p, "position_id"),
        symbol=text(p, "symbol"),
        side=text(p, "side"),
        quantity=decimal(p, "quantity"),
        open_price=decimal(p, "open_price"),
        close_price=decimal(p, "close_price"),
        pnl=decimal(p, "pnl"),
        fee=decimal(p, "fee"),
        status=text(p, "status"),
        close_reason=opt_text(p, "close_reason"),
    )


def _exit(i: dict[str, object]) -> Exit:
    return Exit(
        exit_id=text(i, "id"),
        position_id=text(i, "position_id"),
        kind=text(i, "kind"),
        event=text(i, "event"),
        execution=text(i, "execution"),
        trigger=decimal(i, "trigger_price"),
    )


@dataclass
class AccountState:
    """What the feed has said since we started listening."""

    orders: dict[str, Order] = field(default_factory=dict[str, Order])
    positions: dict[str, Position] = field(default_factory=dict[str, Position])
    exits: dict[str, Exit] = field(default_factory=dict[str, Exit])
    balance: Decimal | None = None
    account_id: str | None = None

    def apply(self, update: AccountUpdate) -> None:
        if self.account_id not in (None, update.account_id):
            raise UnexpectedShape("a message for a different account arrived")
        self.account_id = update.account_id
        self.orders.update({o.order_id: o for o in update.orders})
        self.positions.update({p.position_id: p for p in update.positions})
        self.exits.update({e.exit_id: e for e in update.exits})
        if update.balance is not None:
            self.balance = update.balance

    def open_positions(self) -> list[Position]:
        return [p for p in self.positions.values() if p.status not in ("closed", "waiting")]

    def resting_orders(self) -> list[Order]:
        return [o for o in self.orders.values() if o.status in ("pending", "accepted")]

    def exits_of(self, position_id: str) -> list[Exit]:
        return [e for e in self.exits.values() if e.position_id == position_id]

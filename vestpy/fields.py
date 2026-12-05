"""Read fields out of Vest's JSON strictly: anything unexpected raises UnexpectedShape."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import cast


class UnexpectedShape(Exception):
    pass


def obj(value: object, what: str = "value") -> dict[str, object]:
    if not isinstance(value, dict):
        raise UnexpectedShape(f"{what} is not an object: {value!r}")
    return cast(dict[str, object], value)


def objects(d: Mapping[str, object], key: str) -> list[dict[str, object]]:
    value = d.get(key)
    if not isinstance(value, list):
        raise UnexpectedShape(f"field {key!r} is not a list")
    return [obj(item, key) for item in cast(list[object], value)]


def text(d: Mapping[str, object], key: str) -> str:
    value = d.get(key)
    if not isinstance(value, str):
        raise UnexpectedShape(f"field {key!r} is not text: {value!r}")
    return value


def opt_text(d: Mapping[str, object], key: str) -> str | None:
    return None if d.get(key) is None else text(d, key)


def number(d: Mapping[str, object], key: str) -> float:
    value = as_float(d.get(key))
    if value is None:
        raise UnexpectedShape(f"field {key!r} is not a number: {d.get(key)!r}")
    return value


def opt_number(d: Mapping[str, object], key: str) -> float | None:
    return None if d.get(key) is None else number(d, key)


def decimal(d: Mapping[str, object], key: str) -> Decimal:
    """An amount sent as text, exactly."""
    try:
        value = Decimal(text(d, key))
    except InvalidOperation:
        raise UnexpectedShape(f"field {key!r} is not a number: {d.get(key)!r}") from None
    if not value.is_finite():
        raise UnexpectedShape(f"field {key!r} is not a number: {d.get(key)!r}")
    return value


def opt_decimal(d: Mapping[str, object], key: str) -> Decimal | None:
    return None if d.get(key) is None else decimal(d, key)


def exact(value: object, what: str) -> Decimal:
    """An amount sent as text, exactly, wherever it sits (a list's item, say)."""
    return decimal({what: value}, what)


def as_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        return float(value)
    except ValueError:
        return None

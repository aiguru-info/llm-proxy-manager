"""Shared validation for catalog ingestion and existing SQLite rows."""

from __future__ import annotations

import math


def valid_text(value: object, limit: int) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and value.isprintable()
        and bool(value.strip())
    )


def token_price(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError
    try:
        price = float(value)
    except OverflowError:
        raise ValueError from None
    if not math.isfinite(price) or price < 0:
        raise ValueError
    return price


def token_limit(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, str) and value.isdecimal():
        value = int(value)
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError
    return value

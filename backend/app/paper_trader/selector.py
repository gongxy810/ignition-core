from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from decimal import Decimal


def number(value) -> float | None:
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


@dataclass(frozen=True)
class Contract:
    symbol: str
    expiry: date
    strike: float
    right: str
    delta: float | None
    price: float


def quote_price(row: dict) -> float | None:
    bid, ask = number(row.get("bid_price")), number(row.get("ask_price"))
    if bid is not None and ask is not None and 0 < bid <= ask:
        return float((Decimal(str(bid)) + Decimal(str(ask))) / 2)
    if bid is not None and ask is not None and 0 < ask < bid:
        return None
    last = number(row.get("last_price"))
    return last if last is not None and last > 0 else None


def contract(row: dict) -> Contract | None:
    price, strike = quote_price(row), number(row.get("option_strike_price"))
    right = row.get("option_type")
    if price is None or strike is None or strike <= 0 or right not in ("CALL", "PUT"):
        return None
    try:
        expiry = date.fromisoformat(str(row.get("strike_time"))[:10])
    except ValueError:
        return None
    symbol = str(row.get("code") or f"{expiry}:{right}:{strike:g}")
    return Contract(symbol, expiry, strike, right, number(row.get("option_delta")), price)


def quantity(budget: float, price: float) -> int:
    return int(Decimal(str(budget)) // (Decimal(str(price)) * 100))


def select(rows, today: date, right: str, cfg) -> Contract | None:
    candidates = []
    for row in rows:
        if row.get("option_type") != right:
            continue
        c = contract(row)
        if c is None or (c.expiry - today).days != cfg.dte or not quantity(cfg.budget_per_trade, c.price):
            continue
        if cfg.selection == "delta":
            if c.delta is None or not 0 < abs(c.delta) <= 1:
                continue
            distance = abs(abs(c.delta) - cfg.target_delta)
        else:
            if not cfg.target_price_min <= c.price <= cfg.target_price_max:
                continue
            distance = abs(c.price - (cfg.target_price_min + cfg.target_price_max) / 2)
        candidates.append((distance, c.price, c.strike, c.symbol, c))
    return min(candidates, key=lambda x: x[:-1])[-1] if candidates else None

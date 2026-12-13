"""Position sizing and risk checks. Pure functions, easy to test."""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Optional


def round_price(p: float) -> float:
    # Alpaca accepts 2 decimals for prices >= $1, up to 4 below that.
    return round(p, 2) if p >= 1 else round(p, 4)


def _cents_away(price: float, cents: int) -> float:
    """A valid price at least `cents` from `price`, rounded away from it. (Rounding to
    the nearest tick could land closer than that.)"""
    p = Decimal(str(price)) + Decimal(cents) / 100
    tick = Decimal("0.01") if p >= 1 else Decimal("0.0001")
    return float(p.quantize(tick, rounding=ROUND_CEILING if cents > 0 else ROUND_FLOOR))


def position_qty(equity: float, buying_power: float, price: float, size_pct: float) -> int:
    """Whole shares worth `size_pct`% of equity, capped by available buying power.
    Whole shares are required for bracket orders."""
    if price <= 0 or equity <= 0:
        return 0
    budget = min(equity * size_pct / 100.0, buying_power * 0.98)
    return max(int(budget // price), 0)


def bracket_prices(price: float, stop_loss_pct: float, take_profit_pct: float) -> tuple[Optional[float], Optional[float]]:
    """Returns (take_profit_limit, stop_loss_stop). 0% disables that leg.
    Raises ValueError if a requested stop can't be placed, so that the caller
    skips the entry instead of buying without the protection it asked for."""
    tp = round_price(price * (1 + take_profit_pct / 100.0)) if take_profit_pct > 0 else None
    sl = round_price(price * (1 - stop_loss_pct / 100.0)) if stop_loss_pct > 0 else None
    # Alpaca requires at least a cent between base price and each leg.
    if tp is not None and tp < price + 0.01:
        tp = _cents_away(price, 1)
    if sl is not None and sl > price - 0.01:
        sl = _cents_away(price, -1)
    if sl is not None and sl <= 0:
        raise ValueError(f"price ${price:g} is too low for a stop-loss")
    return tp, sl


def daily_pl_pct(equity: float, last_equity: float) -> float:
    if not last_equity:
        return 0.0
    return (equity - last_equity) / last_equity * 100.0


def daily_loss_breached(equity: float, last_equity: float, max_loss_pct: float) -> bool:
    if max_loss_pct <= 0:
        return False
    return daily_pl_pct(equity, last_equity) <= -max_loss_pct

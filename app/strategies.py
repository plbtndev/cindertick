"""Trading strategies. Each one looks at closed bars for a single symbol and
returns buy / sell / hold. Add your own by subclassing Strategy and registering it."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Sequence

from . import indicators as ind


@dataclass
class Signal:
    action: str  # "buy" | "sell" | "hold"
    reason: str
    indicators: dict[str, Any] = field(default_factory=dict)


@dataclass
class Param:
    label: str
    default: float
    min: float
    max: float
    step: float = 1
    help: str = ""
    integer: bool = False  # bar counts: fractions make no sense


class Strategy:
    key = ""
    name = ""
    description = ""
    params: dict[str, Param] = {}

    def resolve(self, overrides: dict[str, Any] | None) -> dict[str, float]:
        out = {}
        for k, p in self.params.items():
            v = (overrides or {}).get(k, p.default)
            try:
                v = float(v)
            except (TypeError, ValueError):
                v = p.default
            if not math.isfinite(v):
                v = p.default
            if p.integer:
                v = round(v)
            out[k] = min(max(v, p.min), p.max)
        return out

    def min_bars(self, p: dict[str, float]) -> int:
        raise NotImplementedError

    def evaluate(self, closes: Sequence[float], highs: Sequence[float], lows: Sequence[float], p: dict[str, float]) -> Signal:
        raise NotImplementedError

    def describe(self) -> dict:
        return {
            "key": self.key,
            "name": self.name,
            "description": self.description,
            "params": {k: vars(v) for k, v in self.params.items()},
        }


def _r(x: float | None, n: int = 2) -> float | None:
    return None if x is None else round(x, n)


class SmaCrossover(Strategy):
    key = "sma_crossover"
    name = "SMA Crossover"
    description = (
        "Trend following. Buys when the fast moving average crosses above the slow one, "
        "sells when it crosses back below."
    )
    params = {
        "fast": Param("Fast SMA", 10, 2, 100, 1, "Bars in the fast average", integer=True),
        "slow": Param("Slow SMA", 30, 5, 300, 1, "Bars in the slow average", integer=True),
    }

    def min_bars(self, p):
        return int(max(p["fast"], p["slow"])) + 2

    def evaluate(self, closes, highs, lows, p):
        fast_n, slow_n = int(p["fast"]), int(p["slow"])
        if fast_n >= slow_n:
            return Signal("hold", "Fast period must be shorter than slow period")
        if len(closes) < self.min_bars(p):
            return Signal("hold", f"Need {self.min_bars(p)} bars, have {len(closes)}")
        fast, slow = ind.sma(closes, fast_n), ind.sma(closes, slow_n)
        f0, f1, s0, s1 = fast[-2], fast[-1], slow[-2], slow[-1]
        info = {"fast": _r(f1), "slow": _r(s1), "close": _r(closes[-1])}
        if f0 <= s0 and f1 > s1:
            return Signal("buy", f"SMA{fast_n} crossed above SMA{slow_n}", info)
        if f0 >= s0 and f1 < s1:
            return Signal("sell", f"SMA{fast_n} crossed below SMA{slow_n}", info)
        trend = "above" if f1 > s1 else "below"
        return Signal("hold", f"SMA{fast_n} {trend} SMA{slow_n}, no cross", info)


class RsiReversion(Strategy):
    key = "rsi_reversion"
    name = "RSI Mean Reversion"
    description = (
        "Buys oversold dips (RSI below threshold) and sells when overbought. "
        "Optional trend filter only buys when price is above a long SMA."
    )
    params = {
        "period": Param("RSI period", 14, 2, 50, integer=True),
        "oversold": Param("Oversold (buy below)", 30, 5, 50),
        "overbought": Param("Overbought (sell above)", 70, 50, 95),
        "trend_sma": Param("Trend filter SMA (0 = off)", 0, 0, 300, 1, "Only buy above this SMA", integer=True),
    }

    def min_bars(self, p):
        return int(max(p["period"] + 2, p["trend_sma"]))

    def evaluate(self, closes, highs, lows, p):
        if len(closes) < self.min_bars(p):
            return Signal("hold", f"Need {self.min_bars(p)} bars, have {len(closes)}")
        r = ind.rsi(closes, int(p["period"]))[-1]
        info: dict[str, Any] = {"rsi": _r(r, 1), "close": _r(closes[-1])}
        trend_ok = True
        if p["trend_sma"] > 0:
            t = ind.sma(closes, int(p["trend_sma"]))[-1]
            info["trend_sma"] = _r(t)
            trend_ok = t is not None and closes[-1] > t
        if r is None:
            return Signal("hold", "RSI not ready", info)
        if r > p["overbought"]:
            return Signal("sell", f"RSI {r:.1f} > {p['overbought']:.0f} (overbought)", info)
        if r < p["oversold"]:
            if not trend_ok:
                return Signal("hold", f"RSI {r:.1f} oversold but below trend SMA", info)
            return Signal("buy", f"RSI {r:.1f} < {p['oversold']:.0f} (oversold)", info)
        return Signal("hold", f"RSI {r:.1f} neutral", info)


class DonchianBreakout(Strategy):
    key = "donchian_breakout"
    name = "Donchian Breakout"
    description = (
        "Momentum. Buys when price closes above the highest high of the last N bars, "
        "sells when it closes below the lowest low of the last M bars."
    )
    params = {
        "entry": Param("Entry lookback (bars)", 20, 5, 200, integer=True),
        "exit": Param("Exit lookback (bars)", 10, 3, 200, integer=True),
    }

    def min_bars(self, p):
        return int(max(p["entry"], p["exit"])) + 2

    def evaluate(self, closes, highs, lows, p):
        if len(closes) < self.min_bars(p):
            return Signal("hold", f"Need {self.min_bars(p)} bars, have {len(closes)}")
        n, m = int(p["entry"]), int(p["exit"])
        # Channel built from bars *before* the latest one.
        upper = max(highs[-n - 1 : -1])
        lower = min(lows[-m - 1 : -1])
        c = closes[-1]
        info = {"upper": _r(upper), "lower": _r(lower), "close": _r(c)}
        if c > upper:
            return Signal("buy", f"Close {c:.2f} broke {n}-bar high {upper:.2f}", info)
        if c < lower:
            return Signal("sell", f"Close {c:.2f} broke {m}-bar low {lower:.2f}", info)
        return Signal("hold", "Inside channel", info)


STRATEGIES: dict[str, Strategy] = {s.key: s for s in (SmaCrossover(), RsiReversion(), DonchianBreakout())}


def get_strategy(key: str) -> Strategy:
    return STRATEGIES.get(key) or STRATEGIES["sma_crossover"]

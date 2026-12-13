from datetime import datetime, timedelta, timezone

import pytest

from app import indicators as ind
from app.broker import Candle, drop_incomplete
from app.risk import bracket_prices, daily_loss_breached, position_qty
from app.strategies import STRATEGIES


# ------------------------------------------------------------- indicators
def test_sma():
    assert ind.sma([1, 2, 3, 4, 5], 3) == [None, None, 2.0, 3.0, 4.0]


def test_ema_seeds_with_sma():
    out = ind.ema([1, 2, 3, 4], 2)
    assert out[0] is None and out[1] == 1.5
    assert out[2] == pytest.approx(3 * (2 / 3) + 1.5 * (1 / 3))


def test_rsi_extremes():
    assert ind.rsi(list(range(1, 30)), 14)[-1] == 100.0
    assert ind.rsi(list(range(30, 1, -1)), 14)[-1] == pytest.approx(0.0)
    flat = ind.rsi([10.0] * 20, 14)
    assert flat[-1] == 50.0
    assert flat[13] is None


def test_rsi_known_value():
    # Classic Wilder example series
    closes = [44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84, 46.08,
              45.89, 46.03, 45.61, 46.28, 46.28, 46.00]
    r = ind.rsi(closes, 14)
    assert r[14] == pytest.approx(70.46, abs=0.1)


# --------------------------------------------------------------- strategies
def test_sma_crossover_buy_and_sell():
    s = STRATEGIES["sma_crossover"]
    p = s.resolve({"fast": 3, "slow": 5})
    down_then_up = [10, 9, 8, 7, 6, 5, 5, 5, 9]
    sig = s.evaluate(down_then_up, down_then_up, down_then_up, p)
    assert sig.action == "buy", sig.reason
    up_then_down = [5, 6, 7, 8, 9, 10, 10, 10, 6]
    assert s.evaluate(up_then_down, up_then_down, up_then_down, p).action == "sell"
    steady = [5, 6, 7, 8, 9, 10, 11, 12, 13]
    assert s.evaluate(steady, steady, steady, p).action == "hold"


def test_sma_crossover_needs_history():
    s = STRATEGIES["sma_crossover"]
    sig = s.evaluate([1, 2, 3], [1, 2, 3], [1, 2, 3], s.resolve({}))
    assert sig.action == "hold" and "Need" in sig.reason


def test_param_clamping():
    s = STRATEGIES["sma_crossover"]
    p = s.resolve({"fast": 999, "slow": "junk"})
    assert p["fast"] == 100 and p["slow"] == 30


def test_rsi_reversion():
    s = STRATEGIES["rsi_reversion"]
    p = s.resolve({})
    falling = [100 - i for i in range(30)]
    assert s.evaluate(falling, falling, falling, p).action == "buy"
    rising = [100 + i for i in range(30)]
    assert s.evaluate(rising, rising, rising, p).action == "sell"
    # Trend filter blocks buying a downtrend
    p2 = s.resolve({"trend_sma": 20})
    assert s.evaluate(falling, falling, falling, p2).action == "hold"


def test_donchian():
    s = STRATEGIES["donchian_breakout"]
    p = s.resolve({"entry": 5, "exit": 3})
    closes = [10, 10, 10, 10, 10, 10, 10, 12]
    highs = [c + 0.5 for c in closes]
    lows = [c - 0.5 for c in closes]
    assert s.evaluate(closes, highs, lows, p).action == "buy"
    closes = [10] * 7 + [8]
    assert s.evaluate(closes, [c + 0.5 for c in closes], [c - 0.5 for c in closes], p).action == "sell"


# --------------------------------------------------------------------- risk
def test_position_qty():
    assert position_qty(100_000, 200_000, 100, 5) == 50
    assert position_qty(100_000, 1_000, 100, 5) == 9  # capped by buying power
    assert position_qty(1_000, 1_000, 500, 5) == 0


def test_bracket_prices():
    tp, sl = bracket_prices(100, 2, 4)
    assert (tp, sl) == (104.0, 98.0)
    assert bracket_prices(100, 0, 0) == (None, None)
    tp, sl = bracket_prices(0.5, 1, 1)
    assert tp == 0.51 and sl == 0.49


def test_daily_loss():
    assert daily_loss_breached(97_000, 100_000, 3)
    assert not daily_loss_breached(97_100, 100_000, 3)
    assert not daily_loss_breached(50_000, 100_000, 0)


def test_drop_incomplete():
    now = datetime(2026, 1, 5, 15, 10, tzinfo=timezone.utc)
    bars = [Candle(now - timedelta(minutes=30), 1, 1, 1, 1, 1), Candle(now - timedelta(minutes=15), 1, 1, 1, 1, 1)]
    assert len(drop_incomplete(bars, "15Min", now)) == 2
    bars.append(Candle(now - timedelta(minutes=10), 1, 1, 1, 1, 1))
    assert len(drop_incomplete(bars, "15Min", now)) == 2


@pytest.mark.parametrize("price", [0.00004, 0.00005])
def test_bracket_prices_refuse_a_stop_that_rounds_to_nothing(price):
    with pytest.raises(ValueError):
        bracket_prices(price, 50, 0)


def test_strategy_params_are_cleaned():
    s = STRATEGIES["rsi_reversion"]
    closes = [10 + (i % 5) for i in range(60)]
    p = s.resolve({"trend_sma": 0.5, "period": 14.4, "oversold": float("nan")})
    assert p["trend_sma"] == 0 and p["period"] == 14
    assert p["oversold"] == s.params["oversold"].default
    s.evaluate(closes, closes, closes, p)  # used to crash on the fractional average
    assert s.resolve({"trend_sma": 999})["trend_sma"] == 300


@pytest.mark.parametrize("price", [10.006, 10.02, 1.004, 0.5])
def test_bracket_prices_stay_a_cent_away(price):
    tp, sl = bracket_prices(price, 0.01, 0.01)
    assert price - sl >= 0.01 - 1e-9 and tp - price >= 0.01 - 1e-9
    assert price - sl < 0.0201 and tp - price < 0.0201

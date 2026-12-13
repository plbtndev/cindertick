"""Engine decisions against a fake broker — no network."""

from datetime import datetime, timedelta, timezone

import pytest

from app.broker import Candle
from app.config import Settings
from app.engine import Engine
from app.store import BotSettings, Store

BUY_SERIES = [10, 9, 8, 7, 6, 5, 5, 5, 9]  # SMA3 crosses above SMA5 on last bar
SELL_SERIES = [5, 6, 7, 8, 9, 10, 10, 10, 6]
FLAT = [10.0] * 9


def candles(closes):
    t0 = datetime(2026, 1, 5, 15, tzinfo=timezone.utc)
    return [Candle(t0 + timedelta(hours=i), c, c, c, c, 1000) for i, c in enumerate(closes)]


class FakeBroker:
    def __init__(self, series, positions=None, is_open=True, equity=100_000, last_equity=100_000):
        self.series = series
        self._positions = positions or []
        self.is_open = is_open
        self.equity, self.last_equity = equity, last_equity
        self.bought, self.exited = [], []
        self.open_orders = []

    def clock(self):
        return {"is_open": self.is_open}

    def account(self):
        return {
            "equity": self.equity,
            "last_equity": self.last_equity,
            "buying_power": self.equity * 2,
            "trading_blocked": False,
            "account_blocked": False,
        }

    def positions(self):
        return self._positions

    def orders(self, status="all", limit=50, symbols=None):
        return self.open_orders

    def bars(self, symbols, timeframe, bars_needed):
        return {s: candles(self.series[s]) for s in symbols if s in self.series}

    def latest_prices(self, symbols):
        return {s: self.series[s][-1] for s in symbols}

    def buy(self, symbol, qty, take_profit, stop_loss, client_order_id=None):
        self.bought.append((symbol, qty, take_profit, stop_loss))
        return {"id": "x", "symbol": symbol}

    def exit_position(self, symbol):
        self.exited.append(symbol)
        return {"id": "y", "symbol": symbol}


def pos(sym, qty=10):
    return {"symbol": sym, "side": "long", "qty": qty, "unrealized_pl": 1.0}


@pytest.fixture
def make_engine(tmp_path):
    def _make(broker, **overrides):
        store = Store(tmp_path / "t.db")
        s = BotSettings(
            enabled=True,
            watchlist=list(broker.series),
            strategy="sma_crossover",
            strategy_params={"sma_crossover": {"fast": 3, "slow": 5}},
            **overrides,
        )
        store.save_bot_settings(s)
        eng = Engine(store, Settings(_env_file=None), broker_factory=lambda cfg: broker)
        return eng, store

    return _make


def test_buys_on_signal_with_bracket(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES, "BBB": FLAT})
    eng, _ = make_engine(b, position_size_pct=5, stop_loss_pct=2, take_profit_pct=4)
    eng.cycle()
    assert len(b.bought) == 1
    sym, qty, tp, sl = b.bought[0]
    assert sym == "AAA" and qty == 100_000 * 0.05 // 9
    assert tp == pytest.approx(9.36) and sl == pytest.approx(8.82)
    assert eng.signals["AAA"]["note"].startswith("Bought")


def test_dry_run_when_disabled(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES})
    eng, store = make_engine(b)
    s = store.bot_settings()
    s.enabled = False
    store.save_bot_settings(s)
    eng.cycle(manual=True)
    assert b.bought == []
    assert eng.signals["AAA"]["action"] == "buy"
    assert "dry run" in eng.signals["AAA"]["note"]


def test_no_buy_when_market_closed(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES}, is_open=False)
    eng, _ = make_engine(b)
    eng.cycle()  # automatic cycle skips entirely
    assert b.bought == [] and eng.signals == {}
    eng.cycle(manual=True)  # manual scan computes signals but doesn't trade
    assert b.bought == [] and eng.signals["AAA"]["note"] == "Market closed"


def test_sells_held_position(make_engine):
    b = FakeBroker({"AAA": SELL_SERIES}, positions=[pos("AAA")])
    eng, _ = make_engine(b)
    eng.cycle()
    assert b.exited == ["AAA"]


def test_ignores_sell_when_not_held(make_engine):
    b = FakeBroker({"AAA": SELL_SERIES})
    eng, _ = make_engine(b)
    eng.cycle()
    assert b.exited == [] and b.bought == []


def test_no_double_buy(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES}, positions=[pos("AAA")])
    eng, _ = make_engine(b)
    eng.cycle()
    assert b.bought == []
    b2 = FakeBroker({"AAA": BUY_SERIES})
    b2.open_orders = [{"symbol": "AAA", "side": "buy"}]
    eng2, _ = make_engine(b2)
    eng2.cycle()
    assert b2.bought == []


def test_max_positions(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES, "BBB": BUY_SERIES, "CCC": BUY_SERIES}, positions=[pos("ZZZ")])
    eng, _ = make_engine(b, max_positions=2)
    eng.cycle()
    assert [x[0] for x in b.bought] == ["AAA"]
    assert "Max positions" in eng.signals["BBB"]["note"]


def test_daily_loss_halts_entries_but_allows_exits(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES, "BBB": SELL_SERIES}, positions=[pos("BBB")], equity=96_000, last_equity=100_000)
    eng, store = make_engine(b, max_daily_loss_pct=3)
    eng.cycle()
    assert b.bought == []
    assert b.exited == ["BBB"]
    assert eng.state["halted"] is True
    assert any(e["kind"] == "risk" for e in store.events())


def test_cooldown_blocks_reentry(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES})
    eng, _ = make_engine(b, cooldown_minutes=60)
    eng.cycle()
    assert len(b.bought) == 1
    b.bought.clear()
    eng.cycle()  # position not yet reported by fake broker, but cooldown applies
    assert b.bought == []
    assert "Cooldown" in eng.signals["AAA"]["note"]


def test_cycle_error_is_captured(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES})
    b.account = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    eng, store = make_engine(b)
    out = eng.cycle()
    assert "boom" in out["error"] and "boom" in eng.state["last_error"]
    assert store.events(kinds=["error"])

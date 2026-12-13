"""Engine decisions against a fake broker — no network."""

from datetime import datetime, timedelta, timezone

import threading
import time

import pytest

from app.broker import Candle, ExitFailed, OrderRejected, OrderUncertain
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
        self.account_number = "PA1"
        self.day = "2026-01-05"
        self.known_orders = {}  # client_order_id -> order, for find_order

    def clock(self):
        return {"is_open": self.is_open, "timestamp": f"{self.day}T10:00:00-05:00"}

    def find_order(self, client_order_id):
        return self.known_orders.get(client_order_id)

    def close_all(self):
        return {"submitted": [p["symbol"] for p in self._positions], "failed": {}, "unprotected": []}

    def account(self):
        return {
            "account_number": self.account_number,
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


# ------------------------------------------------------------- daily loss halt
def test_halt_is_sticky_for_the_day_and_across_restarts(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES}, equity=96_000)
    eng, store = make_engine(b, max_daily_loss_pct=3)
    eng.cycle()
    b.equity = 100_000  # equity recovers, and the bot restarts
    eng2 = Engine(store, eng.cfg, broker_factory=lambda cfg: b)
    eng2.cycle()
    assert b.bought == [] and eng2.state["halted"] is True
    assert len(store.events(kinds=["risk"])) == 1  # logged once per day
    b.day = "2026-01-06"
    eng2.cycle()
    assert eng2.state["halted"] is False and len(b.bought) == 1


# --------------------------------------------------------------- price checks
@pytest.mark.parametrize("prices", [{}, {"AAA": float("nan")}, {"AAA": 0.0}])
def test_no_buy_without_a_current_price(make_engine, prices):
    b = FakeBroker({"AAA": BUY_SERIES})
    b.latest_prices = lambda symbols: prices
    eng, _ = make_engine(b)
    eng.cycle()
    assert b.bought == [] and "no current price" in eng.signals["AAA"]["note"]


def test_no_buy_when_the_stop_cannot_be_placed(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES})
    b.latest_prices = lambda symbols: {"AAA": 0.00004}
    eng, _ = make_engine(b, stop_loss_pct=2)
    eng.cycle()
    assert b.bought == [] and "too low" in eng.signals["AAA"]["note"]


# ------------------------------------------------------- pausing mid-cycle
def test_pause_during_a_cycle_blocks_its_remaining_orders(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES, "BBB": BUY_SERIES})
    eng, store = make_engine(b)
    prices = b.latest_prices

    def pause_then_price(symbols):
        eng.set_enabled(False)
        return prices(symbols)

    b.latest_prices = pause_then_price
    eng.cycle()
    assert b.bought == [] and "Paused" in eng.signals["AAA"]["note"]


def test_stop_then_restart_does_not_revive_the_old_cycle(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES})
    eng, _ = make_engine(b)
    prices = b.latest_prices

    def off_and_on(symbols):
        eng.set_enabled(False)
        eng.set_enabled(True)
        return prices(symbols)

    b.latest_prices = off_and_on
    eng.cycle()
    assert b.bought == []


def test_close_all_waits_for_the_order_in_flight(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES, "BBB": BUY_SERIES})
    eng, store = make_engine(b)
    in_buy, release, log = threading.Event(), threading.Event(), []
    buy = b.buy

    def slow_buy(*a, **k):
        in_buy.set()
        assert release.wait(5)
        log.append("buy")
        return buy(*a, **k)

    def close_all():
        log.append("close_all")
        return {"submitted": [], "failed": {}, "unprotected": []}

    b.buy, b.close_all = slow_buy, close_all
    cycle = threading.Thread(target=eng.cycle)
    cycle.start()
    assert in_buy.wait(5)
    closer = threading.Thread(target=eng.close_all)
    closer.start()
    deadline = time.time() + 5
    while store.bot_settings().enabled and time.time() < deadline:
        time.sleep(0.01)
    assert log == []  # paused already, but still waiting for the buy
    release.set()
    cycle.join(5)
    closer.join(5)
    assert log == ["buy", "close_all"]  # BBB was never bought


def test_dry_run_never_trades_even_when_enabled(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES, "BBB": SELL_SERIES}, positions=[pos("BBB")])
    eng, _ = make_engine(b)
    out = eng.cycle(manual=True, dry_run=True)
    assert out["dry_run"] is True and b.bought == [] and b.exited == []


# ------------------------------------------------------- uncertain orders
def make_uncertain(b):
    ids = []

    def buy(symbol, qty, tp, sl, client_order_id=None):
        ids.append(client_order_id)
        raise OrderUncertain("timed out")

    b.buy = buy
    return ids


def age_intents(store, seconds):
    intents = store.get_json("pending_orders")
    store.set_json("pending_orders", {k: {**v, "ts": v["ts"] - seconds} for k, v in intents.items()})


def test_uncertain_buy_reserves_its_slot_and_is_not_repeated(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES, "BBB": BUY_SERIES})
    ids = make_uncertain(b)
    eng, store = make_engine(b, max_positions=1, cooldown_minutes=0)
    eng.cycle()
    assert len(ids) == 1  # BBB had no slot left
    assert "unknown" in eng.signals["AAA"]["note"]
    eng.cycle()  # Alpaca doesn't know it yet, and it is too early to give up
    assert len(ids) == 1 and list(store.get_json("pending_orders")) == ids


def test_uncertain_buy_is_settled_when_alpaca_has_it(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES})
    ids = make_uncertain(b)
    eng, store = make_engine(b)
    eng.cycle()
    b.known_orders[ids[0]] = {"id": "z", "symbol": "AAA", "status": "filled"}
    b._positions = [pos("AAA")]
    eng.cycle()
    assert store.get_json("pending_orders") == {} and len(ids) == 1
    assert any("confirmed" in e["message"] for e in store.events(kinds=["trade"]))


def test_uncertain_buy_is_dropped_when_alpaca_never_got_it(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES})
    make_uncertain(b)
    eng, store = make_engine(b)
    eng.cycle()
    age_intents(store, 120)
    eng.cycle()
    assert store.get_json("pending_orders") == {}


def test_rejected_buy_frees_its_slot(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES, "BBB": BUY_SERIES})
    buy = b.buy

    def reject_aaa(symbol, *a, **k):
        if symbol == "AAA":
            raise OrderRejected("not tradable")
        return buy(symbol, *a, **k)

    b.buy = reject_aaa
    eng, store = make_engine(b, max_positions=1)
    eng.cycle()
    assert [x[0] for x in b.bought] == ["BBB"] and store.get_json("pending_orders") == {}


def test_cooldown_is_saved_even_if_the_cycle_dies_later(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES, "BBB": BUY_SERIES})
    buy = b.buy

    def crash_on_bbb(symbol, *a, **k):
        if symbol == "BBB":
            raise KeyboardInterrupt
        return buy(symbol, *a, **k)

    b.buy = crash_on_bbb
    eng, store = make_engine(b)
    with pytest.raises(KeyboardInterrupt):
        eng.cycle()
    assert "AAA" in store.get_json("cooldowns")
    assert [i["symbol"] for i in store.get_json("pending_orders").values()] == ["BBB"]


# ------------------------------------------------------- exits and accounts
def test_unprotected_position_is_flagged_until_it_is_covered(make_engine):
    b = FakeBroker({"AAA": SELL_SERIES}, positions=[pos("AAA")])

    def fail(symbol):
        raise ExitFailed("no stop on AAA", unprotected=True)

    b.exit_position = fail
    eng, store = make_engine(b)
    eng.cycle()
    assert eng.state["unprotected"] == {"AAA": "no stop on AAA"}
    # survives a restart, and clears once a sell order covers the position
    eng2 = Engine(store, eng.cfg, broker_factory=lambda cfg: b)
    assert "AAA" in eng2.state["unprotected"]
    eng2.refresh_unprotected({"AAA"}, [{"symbol": "AAA", "side": "sell"}])
    assert eng2.state["unprotected"] == {} and store.get_json("unprotected") == {}


def test_manual_close_starts_the_cooldown(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES}, positions=[pos("AAA")])
    eng, _ = make_engine(b)
    eng.close_position("AAA")
    b._positions = []
    eng.cycle()
    assert b.exited == ["AAA"] and b.bought == []


def test_changed_account_pauses_and_clears_state(make_engine):
    b = FakeBroker({"AAA": FLAT})
    eng, store = make_engine(b)
    eng.cycle()
    assert store.bot_settings().enabled is True
    store.set_json("cooldowns", {"AAA": time.time()})
    store.set_json("halt_day", b.day)
    b.series, b.account_number = {"AAA": BUY_SERIES}, "LIVE9"
    out = eng.cycle()
    assert out["dry_run"] is True and b.bought == []
    assert store.bot_settings().enabled is False
    assert store.get_json("cooldowns") == {} and store.get_json("halt_day") is None
    eng.set_enabled(True)
    eng.cycle()
    assert len(b.bought) == 1

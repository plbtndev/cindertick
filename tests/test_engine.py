"""Engine decisions against a fake broker — no network."""

from datetime import datetime, timedelta, timezone

import threading
import time

import pytest

from app.broker import Candle, ExitFailed, OrderRejected, OrderUncertain, OtherShares
from app.config import Settings
from app.engine import Conflict, Engine
from app.store import BotSettings, Store

BUY_SERIES = [10, 9, 8, 7, 6, 5, 5, 5, 9]  # SMA3 crosses above SMA5 on last bar
SELL_SERIES = [5, 6, 7, 8, 9, 10, 10, 10, 6]
FLAT = [10.0] * 9


def candles(closes):
    t0 = datetime(2026, 1, 5, 15, tzinfo=timezone.utc)
    return [Candle(t0 + timedelta(hours=i), c, c, c, c, 1000) for i, c in enumerate(closes)]


def known(symbol, filled, status="filled"):
    return {"id": "x", "symbol": symbol, "status": status, "filled_qty": filled, "submitted_at": "2026-01-05T15:00:00Z"}


class FakeBroker:
    def __init__(self, series, positions=None, is_open=True, equity=100_000, last_equity=100_000):
        self.series = series
        self._positions = positions or []
        self.is_open = is_open
        self.equity, self.last_equity = equity, last_equity
        self.bought, self.exited = [], []
        self.open_orders = []
        self.account_number = "PA1"
        self.day = self.day_bought = "2026-01-05"
        self.known_orders = {}  # client_order_id -> order, for find_order
        self.protected, self.stops = [], set()
        # idle: no order closes all of it; selling: an order sells what the stop doesn't cover
        self.sold, self.idle, self.selling = {}, set(), set()
        self.blocked, self.user_bought = {}, False
        self.others = 0  # shares the user bought minus sold since the bot's buy

    def clock(self):
        return {"is_open": self.is_open, "timestamp": f"{self.day}T10:00:00-05:00"}

    def find_order(self, client_order_id):
        return self.known_orders.get(client_order_id)

    def end_order(self, client_order_id):
        order = self.known_orders.get(client_order_id)
        if order and order["status"] not in ("filled", "canceled"):
            order["status"] = "canceled"
        return order

    def protect(self, symbol, qty, take_profit, stop_loss, buy_id):
        assert buy_id.startswith(f"bot-{symbol}-")
        self.protected.append((symbol, qty, take_profit, stop_loss))
        return True

    def stop_protected(self):
        return self.stops

    def trades_since(self, buy, since):
        assert since == f"{self.day_bought}T10:00:00-05:00"  # when the cycle read the positions
        sold = self.sold.get(buy["symbol"], 0)
        return {"net": buy["filled_qty"] - sold + self.others, "sold": sold, "others_bought": self.user_bought}

    def unclosed(self):
        return self.idle

    def exposed(self):
        return self.idle - self.stops - self.selling

    def close_all(self):
        done = [p["symbol"] for p in self._positions]
        return {"submitted": done, "failed": {}, "unprotected": [], "unconfirmed": None}

    def account(self):
        return {
            "account_number": self.account_number,
            "equity": self.equity,
            "last_equity": self.last_equity,
            "buying_power": self.equity * 2,
            "trading_blocked": False,
            "account_blocked": False,
            **self.blocked,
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
        self.known_orders[client_order_id] = known(symbol, qty)
        return {"id": "x", "symbol": symbol}

    def exit_position(self, symbol, only=None):
        self.exited.append(symbol)
        self.only = only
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
    eng.cycle()  # filled, but not in the position list yet: still counts as a position
    assert b.bought == [] and "pending" in eng.signals["AAA"]["note"]
    b.sold["AAA"] = 10_000  # its take-profit has sold everything again
    eng.cycle()
    eng.cycle()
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
        return {"submitted": [], "failed": {}, "unprotected": [], "unconfirmed": None}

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
    store.set_json("pending_orders", {
        k: {**v, "ts": v["ts"] - seconds, "missing": v.get("missing") and v["missing"] - seconds}
        for k, v in intents.items()
    })


def pending(store):
    return [i["symbol"] for i in (store.get_json("pending_orders") or {}).values()]


def test_uncertain_buy_reserves_its_slot_and_is_not_repeated(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES, "BBB": BUY_SERIES})
    ids = make_uncertain(b)
    eng, store = make_engine(b, max_positions=1, cooldown_minutes=0)
    eng.cycle()
    assert len(ids) == 1  # BBB had no slot left
    assert "unknown" in eng.signals["AAA"]["note"]
    age_intents(store, 3600)
    eng.cycle()  # time alone proves nothing: the order may still reach Alpaca
    assert len(ids) == 1 and list(store.get_json("pending_orders")) == ids


def test_uncertain_buy_is_settled_when_alpaca_has_it(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES})
    ids = make_uncertain(b)
    eng, store = make_engine(b)
    eng.cycle()
    b.known_orders[ids[0]] = known("AAA", 555)
    b._positions = [pos("AAA", 555)]
    eng.cycle()
    assert store.get_json("pending_orders") == {} and len(ids) == 1
    assert any("confirmed" in e["message"] for e in store.events(kinds=["trade"]))


def test_only_the_user_can_release_an_unknown_buy(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES})
    ids = make_uncertain(b)
    eng, store = make_engine(b, cooldown_minutes=0)
    eng.cycle()
    eng.cycle()
    assert eng.unknown_buys() == []  # too early to bother anyone
    age_intents(store, 300)
    b.day = "2026-01-06"
    eng.cycle()
    assert len(ids) == 1 and [u["id"] for u in eng.unknown_buys()] == ids
    b.known_orders[ids[0]] = known("AAA", 5, "new")
    with pytest.raises(Conflict):
        eng.release_buy(ids[0])
    b.known_orders.clear()
    eng.release_buy(ids[0])
    assert pending(store) == [] and eng.unknown_buys() == []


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
    assert [x[0] for x in b.bought] == ["BBB"] and pending(store) == ["BBB"]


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
    assert pending(store) == ["AAA", "BBB"]


# ------------------------------------------------------- exits and accounts
def test_unprotected_position_is_flagged_until_it_is_covered(make_engine):
    b = FakeBroker({"AAA": SELL_SERIES}, positions=[pos("AAA")])

    def fail(symbol, only):
        raise ExitFailed("no stop on AAA", unprotected=True)

    b.exit_position = fail
    eng, store = make_engine(b)
    eng.cycle()
    assert eng.state["unprotected"] == {"AAA": "no stop on AAA"}
    # survives a restart, and clears once a stop covers the position
    eng2 = Engine(store, eng.cfg, broker_factory=lambda cfg: b)
    assert "AAA" in eng2.state["unprotected"]
    eng2.refresh_unprotected(b)
    assert "AAA" in eng2.state["unprotected"]
    b.stops = {"AAA"}
    eng2.refresh_unprotected(b)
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
    assert not store.get_json("cooldowns") and store.get_json("halt_day") is None
    eng.set_enabled(True)
    eng.cycle()
    assert len(b.bought) == 1
    # back to the first account, same day: its halt still applies
    b.account_number = "PA1"
    with pytest.raises(Conflict):  # this call is the one that notices the change
        eng.set_enabled(True)
    assert store.bot_settings().enabled is False
    eng.set_enabled(True)
    b.bought.clear()
    eng.cycle()
    assert eng.state["halted"] is True and b.bought == []
    assert "AAA" in store.get_json("cooldowns") and pending(store) == []


@pytest.mark.parametrize("flag", ["trading_blocked", "account_blocked"])
def test_blocked_account_never_trades(make_engine, flag):
    b = FakeBroker({"AAA": BUY_SERIES, "BBB": SELL_SERIES}, positions=[pos("BBB")])
    b.blocked = {flag: True}
    eng, _ = make_engine(b)
    eng.cycle()
    assert b.bought == [] and b.exited == []
    assert "blocked" in eng.signals["AAA"]["note"] and "blocked" in eng.signals["BBB"]["note"]


def test_stop_and_restart_while_the_cycle_waits_for_the_account(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES})
    eng, _ = make_engine(b)
    account = b.account

    def off_and_on():
        b.account = account
        eng.set_enabled(False)
        eng.set_enabled(True)
        return account()

    b.account = off_and_on
    eng.cycle()
    assert b.bought == []


# ------------------------------------------------------- following buys
def test_buy_filled_during_the_cycle_keeps_its_slot(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES, "BBB": BUY_SERIES})
    eng, store = make_engine(b, max_positions=1, cooldown_minutes=0)
    eng.cycle()
    assert [x[0] for x in b.bought] == ["AAA"]
    eng.cycle()  # filled, but neither positions nor open orders show it yet
    assert [x[0] for x in b.bought] == ["AAA"]


def partial(make_engine, age, **settings):
    b = FakeBroker({"AAA": BUY_SERIES})
    eng, store = make_engine(b, **settings)
    eng.cycle()
    cid = next(iter(store.get_json("pending_orders")))
    b.known_orders[cid] = known("AAA", 10, "partially_filled")
    b._positions = [pos("AAA", 10)]
    age_intents(store, age)
    return b, eng, store


def test_partial_fill_gets_its_own_protection(make_engine):
    b, eng, store = partial(make_engine, age=120, stop_loss_pct=2, take_profit_pct=4)
    eng.set_enabled(False)
    eng.settle()  # also while paused
    assert b.protected == [("AAA", 10, 9.36, 8.82)] and pending(store) == []


def test_recent_partial_fill_may_still_complete(make_engine):
    b, eng, store = partial(make_engine, age=5)
    eng.settle()
    assert b.protected == [] and pending(store) == ["AAA"]


def test_partial_fill_that_cannot_be_protected_is_flagged_and_retried(make_engine):
    b, eng, store = partial(make_engine, age=120)
    protect = b.protect

    def fail(*a):
        raise ExitFailed("AAA has no stop", unprotected=True)

    b.protect = fail
    eng.settle()
    eng.settle()
    assert eng.state["unprotected"] == {"AAA": "AAA has no stop"} and pending(store) == ["AAA"]
    assert len(store.events(kinds=["error"])) == 1
    b.protect = protect
    eng.settle()
    assert len(b.protected) == 1 and pending(store) == []


def test_close_all_undoes_a_buy_that_arrives_later(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES})
    ids = make_uncertain(b)
    eng, store = make_engine(b)
    eng.cycle()
    assert "may still reach" in eng.close_all()["failed"]["AAA"]
    b.known_orders[ids[0]] = known("AAA", 555)
    eng.settle()  # trading is paused, the bot still finishes the job
    assert b.exited == [] and pending(store) == ["AAA"]  # not in the position list yet
    b._positions, b.idle = [pos("AAA", 555)], {"AAA"}
    eng.settle()
    assert b.exited == ["AAA"] and b.only == 555 and pending(store) == []


@pytest.mark.parametrize("sold, held", [(555, 7), (0, 600)])
def test_close_all_leaves_shares_bought_by_the_user_since(make_engine, sold, held):
    b = FakeBroker({"AAA": BUY_SERIES})
    ids = make_uncertain(b)
    eng, store = make_engine(b)
    eng.cycle()
    eng.close_all()
    b.known_orders[ids[0]] = known("AAA", 555)
    b.sold["AAA"], b._positions, b.idle = sold, [pos("AAA", held)], {"AAA"}
    eng.settle()
    assert b.exited == [] and pending(store) == []
    # our shares are still in there: the warning stays until that is dealt with
    assert ("AAA" in eng.state["unprotected"]) == (held > 555)
    b.stops = {"AAA"}
    eng.settle()
    assert eng.state["unprotected"] == {}


def test_close_all_keeps_warnings_it_could_not_check(make_engine):
    b = FakeBroker({"AAA": FLAT}, positions=[pos("AAA")])
    eng, _ = make_engine(b)
    eng._set_unprotected({"AAA": "no stop"})
    b.close_all = lambda: {"submitted": [], "failed": {}, "unprotected": [], "unconfirmed": "timed out"}
    eng.close_all()
    assert eng.state["unprotected"] == {"AAA": "no stop"}


def test_loop_settles_while_paused(make_engine, monkeypatch):
    import asyncio

    import app.engine as mod

    monkeypatch.setattr(mod, "SETTLE_SECONDS", 0.05)
    b, eng, store = partial(make_engine, age=120)
    eng.set_enabled(False)

    async def run():
        await eng.start()
        for _ in range(100):
            if not pending(store):
                break
            await asyncio.sleep(0.02)
        await eng.stop()

    asyncio.run(run())
    assert len(b.protected) == 1 and len(b.bought) == 1


def test_fill_settled_between_cycles_keeps_its_slot(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES, "BBB": BUY_SERIES})
    eng, store = make_engine(b, max_positions=1, cooldown_minutes=0)
    eng.cycle()
    eng.settle()  # filled, but the position list is behind
    eng.cycle()
    assert [x[0] for x in b.bought] == ["AAA"] and pending(store) == ["AAA"]
    b._positions = [pos("AAA", b.bought[0][1])]
    eng.settle()
    eng.cycle()
    assert [x[0] for x in b.bought] == ["AAA"] and pending(store) == []


def test_partial_fill_waits_for_its_position(make_engine):
    b, eng, store = partial(make_engine, age=120)
    b._positions = []
    eng.settle()
    assert b.protected == [] and pending(store) == ["AAA"]
    b._positions = [pos("AAA", 10)]
    eng.settle()
    assert len(b.protected) == 1 and pending(store) == []


def test_partial_fill_is_flagged_while_its_cancellation_hangs(make_engine):
    b, eng, store = partial(make_engine, age=120)
    end = b.end_order
    b.end_order = lambda cid: b.known_orders[cid]
    eng.settle()
    assert "no stop-loss yet" in eng.state["unprotected"]["AAA"] and pending(store) == ["AAA"]
    b.end_order, b.stops = end, {"AAA"}
    eng.settle()  # protected now: the warning goes without anyone opening the page
    assert eng.state["unprotected"] == {} and store.get_json("unprotected") == {}


def test_stop_between_admission_and_the_lock(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES})
    eng, _ = make_engine(b)
    real = eng._cycle_lock

    class Lock:
        def acquire(self, blocking=True):
            eng.set_enabled(False)
            eng.set_enabled(True)
            return real.acquire(blocking=blocking)

        def release(self):
            real.release()

    eng._cycle_lock = Lock()
    eng.cycle()
    assert b.bought == []


# ------------------------------------------------------- following closes
def test_close_that_ends_without_selling_is_flagged(make_engine):
    b = FakeBroker({"AAA": FLAT}, positions=[pos("AAA")])
    eng, store = make_engine(b)
    eng.close_position("AAA")
    eng.settle()  # the closing order is still working
    eng.settle()
    assert eng.state["unprotected"] == {}
    b.idle = {"AAA"}  # it was rejected or expired, and the shares are still there
    eng.settle()
    assert eng.state["unprotected"] == {}  # once could be a late position list
    eng.settle()
    assert "AAA" in eng.state["unprotected"] and store.events(kinds=["error"])
    b._positions = []
    eng.settle()
    assert eng.state["unprotected"] == {} and not eng._unsettled()


def test_interrupted_exit_is_picked_up_after_a_restart(make_engine):
    b = FakeBroker({"AAA": FLAT}, positions=[pos("AAA")])
    eng, store = make_engine(b)

    def power_cut(symbol, only):  # after the stop was cancelled, before the sell was sent
        raise KeyboardInterrupt

    b.exit_position, b.idle = power_cut, {"AAA"}
    with pytest.raises(KeyboardInterrupt):
        eng.close_position("AAA")
    eng2 = Engine(store, eng.cfg, broker_factory=lambda cfg: b)
    assert eng2._unsettled()
    eng2.settle()
    eng2.settle()
    assert "AAA" in eng2.state["unprotected"]


@pytest.mark.parametrize("interrupted", [True, False])
def test_close_all_that_cannot_be_confirmed_is_checked_later(make_engine, interrupted):
    b = FakeBroker({"AAA": FLAT}, positions=[pos("AAA"), pos("ZZZ")])
    eng, _ = make_engine(b)

    def close_all():
        if interrupted:
            raise RuntimeError("down")
        return {"submitted": [], "failed": {}, "unprotected": [], "unconfirmed": "timed out"}

    b.close_all, b.idle, b.stops = close_all, {"AAA", "ZZZ"}, {"ZZZ"}
    try:
        eng.close_all()
    except RuntimeError:
        pass
    eng.settle()
    eng.settle()
    assert list(eng.state["unprotected"]) == ["AAA"]  # ZZZ still has its stop


def test_failed_exit_that_kept_its_protection_is_not_followed(make_engine):
    b = FakeBroker({"AAA": FLAT}, positions=[pos("AAA")])
    eng, _ = make_engine(b)

    def fail(symbol, only):
        raise ExitFailed("put back", unprotected=False)

    b.exit_position = fail
    with pytest.raises(ExitFailed):
        eng.close_position("AAA")
    assert not eng._unsettled()


def test_failed_exit_is_always_on_record(make_engine):
    b = FakeBroker({"AAA": FLAT}, positions=[pos("AAA")])
    eng, store = make_engine(b)

    def fail(symbol, only):
        raise ExitFailed("no stop", unprotected=True)

    b.exit_position, seen, save = fail, [], store.set_json

    def watch(key, value):
        save(key, value)
        seen.append("AAA" in (store.get_json("closing") or {}) or "AAA" in (store.get_json("unprotected") or {}))

    store.set_json = watch
    with pytest.raises(ExitFailed):
        eng.close_position("AAA")
    assert all(seen[seen.index(True):]) and store.get_json("unprotected") == {"AAA": "no stop"}


def test_accepted_close_keeps_an_earlier_warning_until_it_is_sold(make_engine):
    b = FakeBroker({"AAA": FLAT}, positions=[pos("AAA")])
    eng, _ = make_engine(b)
    eng._set_unprotected({"AAA": "no stop"})
    eng.close_position("AAA")
    assert eng.state["unprotected"] == {"AAA": "no stop"}
    b._positions = []
    eng.settle()
    assert eng.state["unprotected"] == {} and not eng._unsettled()


def test_close_all_is_followed_too(make_engine):
    b = FakeBroker({"AAA": FLAT}, positions=[pos("AAA")])
    eng, _ = make_engine(b)
    eng.close_all()
    b.idle = {"AAA"}
    eng.settle()
    eng.settle()
    assert "AAA" in eng.state["unprotected"]


@pytest.mark.parametrize("sold_later", [False, True])
def test_close_all_follows_what_it_could_not_close(make_engine, sold_later):
    b = FakeBroker({"AAA": FLAT}, positions=[pos("AAA")])
    eng, _ = make_engine(b)
    b.close_all = lambda: {"submitted": [], "failed": {"AAA": "still open"}, "unprotected": [], "unconfirmed": None}
    eng.close_all()
    b.idle = {"AAA"}
    if sold_later:
        b._positions, b.idle = [], set()
    eng.settle()
    eng.settle()
    assert ("AAA" in eng.state["unprotected"]) is not sold_later
    if sold_later:
        assert not eng._unsettled()  # nothing left to follow


def test_warning_stays_while_a_late_buy_is_followed(make_engine):
    """Close all left AAA without a stop-loss, and a late buy of ours may have shares that
    the position list doesn't show yet. An empty list must not end the warning then."""
    b = FakeBroker({"AAA": FLAT}, positions=[pos("AAA")])
    eng, _ = make_engine(b)
    b.close_all = lambda: {"submitted": [], "failed": {"AAA": "no stop"}, "unprotected": ["AAA"], "unconfirmed": None}
    eng._save_intent("bot-AAA-late", {"symbol": "AAA", "qty": 5, "ts": time.time(), "tp": None, "sl": None})
    eng.close_all()
    b._positions = []
    eng.settle()  # Alpaca doesn't know the buy yet: still followed
    assert "AAA" in eng.state["unprotected"]
    eng._save_intent("bot-AAA-late", None)
    eng.settle()
    assert eng.state["unprotected"] == {}


def test_stop_that_relies_on_a_waiting_sale_is_followed(make_engine):
    b = FakeBroker({"AAA": FLAT}, positions=[pos("AAA")])
    eng, _ = make_engine(b)

    def fail(symbol, only):
        raise ExitFailed("put back for five, five are being sold", unprotected=False, selling=True)

    b.exit_position, b.idle, b.selling = fail, {"AAA"}, {"AAA"}
    with pytest.raises(ExitFailed):
        eng.close_position("AAA")
    for _ in range(3):
        eng.settle()
    assert eng.state["unprotected"] == {} and eng._unsettled()
    b.selling = set()  # that sale expired
    eng.settle()
    eng.settle()
    assert "AAA" in eng.state["unprotected"]


def test_closing_a_position_also_sells_what_its_buy_still_delivers(make_engine):
    b, eng, store = partial(make_engine, age=5)
    eng._save_intent("other", {"symbol": "BBB", "qty": 1, "cost": 1, "ts": time.time(), "tp": None, "sl": None})
    eng.close_position("AAA")
    assert [i.get("flatten") for i in store.get_json("pending_orders").values()] == [True, None]
    b.sold["AAA"], b._positions, b.idle = 4, [pos("AAA", 6)], {"AAA"}  # six came too late for the sale
    eng.settle()
    assert b.exited == ["AAA", "AAA"] and b.protected == [] and pending(store) == ["BBB"]


def test_late_buy_is_followed_until_every_share_is_sold(make_engine):
    b, eng, store = partial(make_engine, age=5)
    eng.close_all()
    b._positions, b.idle = [pos("AAA", 4)], {"AAA"}
    eng.settle()
    assert b.exited == ["AAA"] and pending(store) == ["AAA"]
    b.sold["AAA"], b._positions = 4, [pos("AAA", 6)]
    eng.settle()
    assert b.exited == ["AAA", "AAA"] and pending(store) == []


def test_late_buy_is_left_to_a_sale_that_covers_everything(make_engine):
    b, eng, store = partial(make_engine, age=5)
    eng.close_position("AAA")
    b._positions = [pos("AAA", 15)]  # yours too, and an order for all 15 is waiting
    eng.settle()
    assert b.exited == ["AAA"] and eng.state["unprotected"] == {}
    assert pending(store) == [] and eng._unsettled()


def test_trading_cannot_be_enabled_while_close_all_runs(make_engine):
    b = FakeBroker({"AAA": FLAT}, positions=[pos("AAA")])
    eng, store = make_engine(b)
    close, refused = b.close_all, []

    def enable_from_another_phone():
        with pytest.raises(Conflict):
            eng.set_enabled(True)
        refused.append(True)
        return close()

    b.close_all = enable_from_another_phone
    eng.close_all()
    assert refused and store.bot_settings().enabled is False
    b.close_all = lambda: (_ for _ in ()).throw(RuntimeError("down"))
    with pytest.raises(RuntimeError):
        eng.close_all()
    assert eng.set_enabled(True) is True  # possible again, also after a failure


def test_a_smaller_position_does_not_settle_a_filled_buy(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES})
    eng, store = make_engine(b)
    eng.cycle()
    filled = b.bought[0][1]
    b._positions, b.others = [pos("AAA", 1)], 1  # bought by hand; ours aren't listed yet
    eng.settle()
    b.sold["AAA"], b.others = filled, filled + 1  # as many sold, but of others bought by hand
    eng.settle()
    assert pending(store) == ["AAA"] and b.protected == []  # its own bracket protects it
    b._positions = [pos("AAA", filled + 1)]
    eng.settle()
    assert pending(store) == []


def test_a_sale_of_other_shares_does_not_settle_a_partial_fill(make_engine):
    b, eng, store = partial(make_engine, age=120)
    b.sold["AAA"], b.others, b._positions = 10, 10, []  # you bought and sold ten; ours aren't listed
    eng.settle()
    age_intents(store, 86400)
    eng.settle()
    assert pending(store) == ["AAA"] and eng.unknown_buys()  # no time limit: the user is asked
    b._positions, b.idle = [pos("AAA", 10)], {"AAA"}
    eng.settle()
    eng.settle()
    assert pending(store) == [] and "AAA" in eng.state["unprotected"]


def test_partial_fill_that_is_sold_is_settled_at_once(make_engine):
    b, eng, store = partial(make_engine, age=120)
    b.sold["AAA"], b._positions = 10, []
    eng.settle()
    assert pending(store) == [] and eng.unknown_buys() == []


def test_shares_sold_while_the_buy_was_filling_are_not_missing(make_engine):
    b, eng, store = partial(make_engine, age=120)
    b.others, b._positions = -6, [pos("AAA", 4)]
    eng.settle()
    assert len(b.protected) == 1 and pending(store) == []


def test_shares_held_before_the_buy_count_too(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES}, positions=[{**pos("AAA", -5), "side": "short"}])
    eng, store = make_engine(b)
    eng.cycle()
    filled = b.bought[0][1]
    b._positions = [pos("AAA", filled - 5)]
    eng.settle()
    assert pending(store) == []


def test_warning_that_could_not_be_saved_is_saved_next_time(make_engine):
    b = FakeBroker({"AAA": FLAT})
    eng, store = make_engine(b)
    save, store.set_json = store.set_json, lambda *a: (_ for _ in ()).throw(OSError("disk full"))
    with pytest.raises(OSError):
        eng._set_unprotected({"AAA": "no stop"})
    store.set_json = save
    eng._set_unprotected({"AAA": "no stop"})
    assert store.get_json("unprotected") == {"AAA": "no stop"}


def test_cycle_cannot_start_halfway_through_a_stop(make_engine):
    """It would count as newer than the stop, and trade if you switch on again."""
    b = FakeBroker({"AAA": BUY_SERIES})
    eng, store = make_engine(b)
    update, cycles = store.update_bot_settings, []

    def slow_write(**changes):
        if not cycles:
            cycles.append(threading.Thread(target=eng.cycle))
            cycles[0].start()
            time.sleep(0.2)
            assert eng.state["busy"] is False  # waiting for the stop to finish
        return update(**changes)

    store.update_bot_settings = slow_write
    eng.set_enabled(False)
    cycles[0].join(5)
    assert b.bought == [] and eng.state["last_run"]


def test_giving_up_on_missing_shares_does_not_cancel_the_sale_of_the_others(make_engine):
    b, eng, store = partial(make_engine, age=5)
    eng.close_all()
    b._positions, b.idle = [pos("AAA", 4)], {"AAA"}
    eng.settle()
    age_intents(store, 300)
    eng.release_buy(eng.unknown_buys()[0]["id"])
    b.exited.clear()
    eng.settle()
    assert b.exited == ["AAA"] and pending(store) == []


def test_shares_the_user_bought_since_are_never_sold(make_engine):
    """Ours were sold before the buy ended, and the same number was bought by hand."""
    b, eng, store = partial(make_engine, age=5)
    eng.close_position("AAA")
    b.exited.clear()
    b.user_bought, b.idle = True, {"AAA"}
    eng.settle()
    assert b.exited == [] and len(b.protected) == 1
    assert "were not sold" in eng.state["unprotected"]["AAA"] and pending(store) == []


def test_shares_bought_at_the_last_moment_are_not_sold(make_engine):
    b, eng, store = partial(make_engine, age=5)
    eng.close_position("AAA")
    b.idle = {"AAA"}
    b.exit_position = lambda symbol, only: (_ for _ in ()).throw(OtherShares(symbol))
    eng.settle()
    assert len(b.protected) == 1 and pending(store) == []
    assert "were not sold" in eng.state["unprotected"]["AAA"]


@pytest.mark.parametrize("fails, selling", [(False, False), (True, False), (True, True)])
def test_strategy_exit_also_sells_what_a_buy_still_delivers(make_engine, fails, selling):
    b, eng, store = partial(make_engine, age=5)
    b.series["AAA"] = SELL_SERIES
    if fails:
        b.exit_position = lambda s, only: (_ for _ in ()).throw(ExitFailed("put back", unprotected=False, selling=selling))
    eng.cycle()
    intent = next(iter(store.get_json("pending_orders").values()))
    # if nothing was sold, the strategy decides again; a sale that has begun is finished
    assert bool(intent.get("flatten")) is (not fails or selling)


def test_old_close_all_dialog_does_not_pause_another_account(make_engine):
    b = FakeBroker({"AAA": FLAT}, positions=[pos("AAA")])
    eng, store = make_engine(b)
    eng.ensure_account()
    with pytest.raises(Conflict):
        eng.close_all("paper:OTHER")
    assert store.bot_settings().enabled is True
    with pytest.raises(Conflict):
        eng.close_all("")
    assert store.bot_settings().enabled is True


# ------------------------------------------------------- account changes
@pytest.mark.parametrize("unfinished", [True, False])
def test_unfinished_work_on_the_old_account_is_reported(make_engine, unfinished):
    b = FakeBroker({"AAA": FLAT})
    eng, store = make_engine(b)
    eng.ensure_account()
    if unfinished:
        eng._save_intent("c1", {"symbol": "BBB", "qty": 1, "cost": 1, "ts": 1.0, "tp": None, "sl": None})
        eng._track_close("CCC")
        eng._track_close("*")
        eng._set_unprotected({"AAA": "no stop"})
    b.account_number = "PA2"
    eng.verify_account(b.account())
    said = [e["message"] for e in store.events(kinds=["error"])]
    assert len(said) == unfinished
    assert not unfinished or "(paper): all positions, AAA, BBB, CCC." in said[0]


def test_new_account_never_touches_the_old_ones_state(make_engine):
    b = FakeBroker({"AAA": FLAT}, positions=[pos("AAA")])
    eng, store = make_engine(b)
    eng.ensure_account()
    eng._set_unprotected({"OLD": "no stop"})
    eng._save_intent("c1", {"symbol": "OLD", "qty": 1, "cost": 1, "ts": 1.0, "tp": None, "sl": None})
    b.account_number = "PA2"
    for act in (lambda e: e.refresh_unprotected(b), lambda e: e.close_all(), lambda e: e.close_position("AAA")):
        fresh = Engine(store, eng.cfg, broker_factory=lambda cfg: b)  # startup could not verify
        store.set_json("account_identity", "paper:PA1")
        store.set_many({"unprotected": {"OLD": "no stop"}, "pending_orders": {"c1": {"symbol": "OLD", "ts": 1.0}}})
        fresh.state["unprotected"] = {"OLD": "no stop"}
        act(fresh)
        saved = store.get_json("state:paper:PA1")
        assert saved["unprotected"] == {"OLD": "no stop"}
        assert saved["pending_orders"] == {"c1": {"symbol": "OLD", "ts": 1.0}}
        assert fresh.account == "paper:PA2"


def test_crash_during_an_account_change_loses_nothing(make_engine):
    b = FakeBroker({"AAA": FLAT})
    eng, store = make_engine(b)
    eng.ensure_account()
    store.set_json("halt_day", b.day)
    b.account_number = "PA2"
    write = store._write

    def crash(rows):
        if any(k == "account_identity" for k, _ in rows):
            raise RuntimeError("power cut")
        write(rows)

    store._write = crash
    with pytest.raises(RuntimeError):
        eng.verify_account(b.account())
    store._write = write
    assert store.get_json("halt_day") == b.day and store.get_json("account_identity") == "paper:PA1"
    eng.verify_account(b.account())
    assert store.get_json("state:paper:PA1")["halt_day"] == b.day and store.get_json("halt_day") is None


# ------------------------------------------------------- late requests and scans
def test_a_stop_beats_an_enable_request_that_was_on_its_way(make_engine):
    b = FakeBroker({"AAA": FLAT})
    eng, store = make_engine(b)
    eng.set_enabled(False)
    account = b.account

    def stopped_meanwhile():
        b.account = account
        eng.close_all()
        return account()

    b.account = stopped_meanwhile
    with pytest.raises(Conflict, match="stopped in the meantime"):
        eng.set_enabled(True)
    assert store.bot_settings().enabled is False
    epoch = eng.stop_epoch
    eng.set_enabled(False)
    with pytest.raises(Conflict):
        eng.set_enabled(True, epoch)


def test_scan_does_not_settle_orders(make_engine):
    b, eng, store = partial(make_engine, age=120, max_positions=1)
    eng.cycle(manual=True, dry_run=True)
    assert b.protected == [] and pending(store) == ["AAA"]
    eng.cycle()
    assert len(b.protected) == 1


def test_partial_fill_sold_and_replaced_by_the_user_is_left_alone(make_engine):
    b, eng, store = partial(make_engine, age=120)
    b.sold["AAA"], b._positions = 10, [pos("AAA", 50)]
    b.stops, b.idle = {"AAA"}, {"AAA"}
    eng.settle()
    assert b.protected == [] and pending(store) == []
    eng.settle()
    assert eng.state["unprotected"] == {} and not eng._unsettled()


@pytest.mark.parametrize("sold", [10, 0])
def test_shares_left_without_a_stop_after_a_partial_fill_are_flagged(make_engine, sold):
    """A fraction of a share, or a sale that may have been of other shares."""
    b, eng, store = partial(make_engine, age=120)
    b.sold["AAA"], b.idle = sold, {"AAA"}
    eng.settle()
    assert pending(store) == [] and eng.state["unprotected"] == {}  # lists may be behind
    eng.settle()
    assert "AAA" in eng.state["unprotected"]


def test_partial_fill_is_followed_until_all_its_shares_show_up(make_engine):
    b, eng, store = partial(make_engine, age=120)
    b._positions = [pos("AAA", 4)]
    eng.settle()
    assert len(b.protected) == 1 and pending(store) == ["AAA"]
    b._positions = [pos("AAA", 10)]
    eng.settle()
    assert len(b.protected) == 2 and pending(store) == []


def test_only_the_user_can_give_up_on_missing_shares(make_engine):
    b, eng, store = partial(make_engine, age=120, stop_loss_pct=2, take_profit_pct=4)
    b._positions = [pos("AAA", 4)]  # late, or you sold some while it was still buying
    eng.settle()
    assert eng.unknown_buys() == []
    age_intents(store, 86400)
    eng.settle()
    assert pending(store) == ["AAA"]
    cid = eng.unknown_buys()[0]["id"]  # the user is asked
    b._positions = [pos("AAA", 10)]
    with pytest.raises(Conflict):
        eng.release_buy(cid)
    b._positions, b.idle = [pos("AAA", 4)], {"AAA"}
    b.protected.clear()
    eng.release_buy(cid)
    with pytest.raises(Conflict):
        eng.release_buy(cid)
    eng.settle()  # the four are still seen to
    assert b.protected == [("AAA", 10, 9.36, 8.82)] and pending(store) == []  # at most what is held
    eng.settle()
    assert "AAA" in eng.state["unprotected"]  # placing it didn't help


def test_failed_lookups_do_not_hide_a_partial_fill(make_engine):
    b, eng, store = partial(make_engine, age=5)
    eng.settle()  # seen, but still fresh
    assert eng.state["unprotected"] == {}
    find, b.find_order = b.find_order, lambda cid: (_ for _ in ()).throw(RuntimeError("down"))
    eng.settle()
    assert eng.state["unprotected"] == {}
    age_intents(store, 120)
    eng.settle()
    assert "10 shares of a partly filled buy have no stop-loss yet" in eng.state["unprotected"]["AAA"]
    b.find_order, b.end_order = find, b.find_order
    eng.settle()  # now the lookup inside the cancellation fails
    assert "AAA" in eng.state["unprotected"] and pending(store) == ["AAA"]
    assert len(store.events(kinds=["error"])) == 1


def test_late_partial_buy_next_to_the_users_shares_is_protected(make_engine):
    b, eng, store = partial(make_engine, age=120, stop_loss_pct=2, take_profit_pct=4)
    eng.close_all()
    b._positions, b.idle = [pos("AAA", 15)], {"AAA"}
    eng.settle()
    assert b.exited == [] and b.protected == [("AAA", 10, 9.36, 8.82)]
    assert "10 shares" in eng.state["unprotected"]["AAA"] and pending(store) == []


def test_fill_stays_reserved_on_later_days(make_engine):
    b = FakeBroker({"AAA": BUY_SERIES, "BBB": BUY_SERIES})
    eng, store = make_engine(b, max_positions=1, cooldown_minutes=0)
    eng.cycle()
    b.day = "2026-01-07"  # good-till-cancelled: it filled days later, and positions lag
    eng.settle()
    eng.cycle()
    assert [x[0] for x in b.bought] == ["AAA"] and pending(store) == ["AAA"]
    age_intents(store, 300)
    cid = eng.unknown_buys()[0]["id"]  # by now the user is asked
    b._positions = [pos("AAA", b.bought[0][1])]
    with pytest.raises(Conflict):
        eng.release_buy(cid)
    b._positions = []
    eng.release_buy(cid)
    assert pending(store) == []


def test_partial_fill_is_kept_on_later_days_until_protected(make_engine):
    b, eng, store = partial(make_engine, age=120)
    b._positions, b.day = [], "2026-01-07"
    eng.settle()  # no position, no sale: the shares must be somewhere
    assert pending(store) == ["AAA"] and b.protected == []
    b._positions = [pos("AAA", 10)]
    eng.settle()
    assert len(b.protected) == 1 and pending(store) == []


def test_warning_stays_until_a_partial_fill_shows_up_as_a_position(make_engine):
    b, eng, store = partial(make_engine, age=120)
    b.end_order = lambda cid: b.known_orders[cid]
    b._positions = []
    eng.settle()
    eng.refresh_unprotected(b)
    assert "AAA" in eng.state["unprotected"]


def test_stop_counts_before_the_switch_can_be_turned_back_on(make_engine):
    b = FakeBroker({"AAA": FLAT})
    eng, store = make_engine(b)
    before, seen, update = eng.stop_epoch, [], store.update_bot_settings

    def watch(**changes):
        seen.append((changes["enabled"], eng._stop_epoch, eng._switch_lock.locked()))
        return update(**changes)

    store.update_bot_settings = watch
    eng.set_enabled(False)
    eng.set_enabled(True)
    assert seen == [(False, before + 1, True), (True, before + 1, True)]

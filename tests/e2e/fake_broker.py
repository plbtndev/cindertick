"""A deterministic stand-in for app.broker.Broker. Used by the Playwright suite
and by `python -m tests.e2e.serve_demo` to preview the UI without Alpaca keys."""

from __future__ import annotations

import math
import random
import time
from datetime import datetime, timedelta, timezone

from app.broker import Candle


class FakeBroker:
    paper = True

    def __init__(self):
        self.calls: list[tuple] = []
        self._positions = [
            {"symbol": "NVDA", "side": "long", "qty": 42, "avg_entry_price": 181.20, "current_price": 188.94,
             "market_value": 7935.48, "unrealized_pl": 325.08, "unrealized_plpc": 0.0427},
            {"symbol": "AAPL", "side": "long", "qty": 25, "avg_entry_price": 241.10, "current_price": 237.62,
             "market_value": 5940.50, "unrealized_pl": -87.00, "unrealized_plpc": -0.0144},
            {"symbol": "SPY", "side": "long", "qty": 43, "avg_entry_price": 668.40, "current_price": 681.45,
             "market_value": 29302.35, "unrealized_pl": 561.15, "unrealized_plpc": 0.0195},
        ]
        now = datetime.now(timezone.utc)
        self._orders = [
            {"id": "o-tp", "symbol": "NVDA", "side": "sell", "type": "limit", "order_class": "bracket", "qty": 42,
             "filled_qty": 0, "limit_price": 188.45, "status": "new", "submitted_at": now.isoformat()},
            {"id": "o-sl", "symbol": "NVDA", "side": "sell", "type": "stop", "order_class": "bracket", "qty": 42,
             "filled_qty": 0, "stop_price": 177.58, "status": "held", "submitted_at": now.isoformat()},
            {"id": "o-buy", "symbol": "NVDA", "side": "buy", "type": "market", "order_class": "bracket", "qty": 42,
             "filled_qty": 42, "filled_avg_price": 181.20, "status": "filled",
             "submitted_at": (now - timedelta(hours=5)).isoformat()},
            {"id": "o-msft", "symbol": "MSFT", "side": "sell", "type": "market", "order_class": "simple", "qty": 12,
             "filled_qty": 12, "filled_avg_price": 512.33, "status": "filled",
             "submitted_at": (now - timedelta(days=1)).isoformat()},
        ]

    # reads
    def clock(self):
        now = datetime.now(timezone.utc)
        return {"timestamp": now.isoformat(), "is_open": True,
                "next_open": (now + timedelta(days=1)).isoformat(), "next_close": (now + timedelta(hours=3)).isoformat()}

    def account(self):
        return {"account_number": "PA3XDEMO", "status": "ACTIVE", "currency": "USD", "equity": 104_382.17,
                "last_equity": 103_611.40, "cash": 61_204.55, "buying_power": 165_586.72,
                "portfolio_value": 104_382.17, "long_market_value": 43_177.62, "daytrade_count": 1,
                "pattern_day_trader": False, "trading_blocked": False, "account_blocked": False}

    def positions(self):
        return list(self._positions)

    def orders(self, status="all", limit=50, symbols=None):
        out = self._orders
        if status == "open":
            out = [o for o in out if o["status"] in ("new", "held")]
        if symbols:
            out = [o for o in out if o["symbol"] in symbols]
        return out[:limit]

    def portfolio_history(self, period="1M", timeframe=None):
        rnd = random.Random(7)
        n, step = (78, 300) if period == "1D" else (60, 86400)
        t0 = int(time.time()) - n * step
        v, pts = 100_000.0, []
        for i in range(n):
            v *= 1 + rnd.gauss(0.0009, 0.006)
            pts.append({"t": t0 + i * step, "equity": round(v, 2)})
        return {"points": pts, "base_value": 100_000, "timeframe": timeframe}

    def bars(self, symbols, timeframe, bars_needed):
        t0 = datetime.now(timezone.utc) - timedelta(hours=bars_needed + 2)
        out = {}
        for k, sym in enumerate(symbols):
            base = 100 + k * 40
            closes = [base + math.sin(i / (3 + k)) * 4 + i * 0.05 * (1 if k % 2 else -1) for i in range(bars_needed)]
            if sym == "QQQ":  # steady decline, then a jump: a fresh SMA cross -> BUY
                closes = [300 - 0.1 * i for i in range(bars_needed)]
                closes[-1] += 25
            out[sym] = [Candle(t0 + timedelta(hours=i), c, c + 1, c - 1, c, 1) for i, c in enumerate(closes)]
        return out

    def latest_prices(self, symbols):
        return {s: 300.0 for s in symbols}

    def find_order(self, client_order_id):
        return None

    def stop_protected(self):
        return set()

    def sold_from(self, buy):
        return 0

    def net_since(self, buy):
        return 0

    def bought_since(self, buy):
        return False

    def unclosed(self):
        return set()

    def exposed(self):
        return set()

    # writes
    def buy(self, symbol, qty, take_profit, stop_loss, client_order_id=None):
        self.calls.append(("buy", symbol, qty))
        return {"id": f"b-{symbol}", "symbol": symbol}

    def exit_position(self, symbol):
        self.calls.append(("exit", symbol))
        self._positions = [p for p in self._positions if p["symbol"] != symbol]
        return {"id": f"x-{symbol}", "symbol": symbol}

    def close_all(self):
        self.calls.append(("close_all",))
        closed = sorted(p["symbol"] for p in self._positions)
        self._positions = []
        self._orders = [o for o in self._orders if o["status"] not in ("new", "held")]
        return {"submitted": closed, "failed": {}, "unprotected": [], "unconfirmed": None}

    def cancel_order(self, order_id):
        self.calls.append(("cancel", order_id))
        self._orders = [o for o in self._orders if o["id"] != order_id]

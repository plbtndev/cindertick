"""Thin wrapper over alpaca-py. Everything returned is plain, JSON-friendly data so
the rest of the app (and tests) never touch SDK models."""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, StockLatestTradeRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderClass, OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import (
    GetOrdersRequest,
    MarketOrderRequest,
    StopLossRequest,
    TakeProfitRequest,
)

# UI-selectable bar timeframes -> (alpaca TimeFrame, minutes per bar)
TIMEFRAMES: dict[str, tuple[TimeFrame, int]] = {
    "5Min": (TimeFrame(5, TimeFrameUnit.Minute), 5),
    "15Min": (TimeFrame(15, TimeFrameUnit.Minute), 15),
    "30Min": (TimeFrame(30, TimeFrameUnit.Minute), 30),
    "1Hour": (TimeFrame(1, TimeFrameUnit.Hour), 60),
    "1Day": (TimeFrame(1, TimeFrameUnit.Day), 1440),
}


@dataclass
class Candle:
    t: datetime
    o: float
    h: float
    l: float
    c: float
    v: float


def _v(x: Any) -> Any:
    """Enum -> its value, everything else unchanged."""
    return getattr(x, "value", x)


def _f(x: Any) -> Optional[float]:
    return None if x is None or x == "" else float(x)


def _iso(x: Optional[datetime]) -> Optional[str]:
    return x.isoformat() if x else None


def lookback_start(timeframe: str, bars_needed: int, now: Optional[datetime] = None) -> datetime:
    """How far back to request so we get at least `bars_needed` completed bars."""
    now = now or datetime.now(timezone.utc)
    minutes = TIMEFRAMES[timeframe][1]
    if minutes >= 1440:
        days = bars_needed * 1.5 + 10
    else:
        # ~16 hours/day of IEX bars incl. extended hours, but be conservative
        # and assume 6.5 regular hours over 5 of 7 days.
        trading_days = bars_needed * minutes / (6.5 * 60)
        days = trading_days * 7 / 5 + 5
    return now - timedelta(days=days)


def drop_incomplete(candles: list[Candle], timeframe: str, now: Optional[datetime] = None) -> list[Candle]:
    """Remove the still-forming last bar so signals only use closed bars."""
    now = now or datetime.now(timezone.utc)
    minutes = TIMEFRAMES[timeframe][1]
    if candles and candles[-1].t + timedelta(minutes=minutes) > now:
        return candles[:-1]
    return candles


class Broker:
    def __init__(self, api_key: str, secret_key: str, paper: bool, feed: str = "iex"):
        self.paper = paper
        self.trading = TradingClient(api_key, secret_key, paper=paper)
        self.data = StockHistoricalDataClient(api_key, secret_key)
        self.feed = DataFeed.SIP if feed.lower() == "sip" else DataFeed.IEX

    # ---------------------------------------------------------------- reads
    def clock(self) -> dict:
        c = self.trading.get_clock()
        return {
            "timestamp": _iso(c.timestamp),
            "is_open": bool(c.is_open),
            "next_open": _iso(c.next_open),
            "next_close": _iso(c.next_close),
        }

    def account(self) -> dict:
        a = self.trading.get_account()
        return {
            "account_number": a.account_number,
            "status": _v(a.status),
            "currency": a.currency,
            "equity": _f(a.equity),
            "last_equity": _f(a.last_equity),
            "cash": _f(a.cash),
            "buying_power": _f(a.buying_power),
            "portfolio_value": _f(a.portfolio_value),
            "long_market_value": _f(a.long_market_value),
            "daytrade_count": a.daytrade_count,
            "pattern_day_trader": bool(a.pattern_day_trader),
            "trading_blocked": bool(a.trading_blocked),
            "account_blocked": bool(a.account_blocked),
        }

    def positions(self) -> list[dict]:
        out = []
        for p in self.trading.get_all_positions():
            out.append(
                {
                    "symbol": p.symbol,
                    "side": _v(p.side),
                    "qty": _f(p.qty),
                    "qty_available": _f(getattr(p, "qty_available", None)),
                    "avg_entry_price": _f(p.avg_entry_price),
                    "current_price": _f(p.current_price),
                    "market_value": _f(p.market_value),
                    "cost_basis": _f(p.cost_basis),
                    "unrealized_pl": _f(p.unrealized_pl),
                    "unrealized_plpc": _f(p.unrealized_plpc),
                    "unrealized_intraday_pl": _f(p.unrealized_intraday_pl),
                    "change_today": _f(p.change_today),
                }
            )
        return out

    def orders(self, status: str = "all", limit: int = 50, symbols: Optional[list[str]] = None) -> list[dict]:
        req = GetOrdersRequest(
            status=QueryOrderStatus(status),
            limit=limit,
            nested=False,
            symbols=symbols or None,
        )
        return [self._order(o) for o in self.trading.get_orders(filter=req)]

    @staticmethod
    def _order(o: Any) -> dict:
        return {
            "id": str(o.id),
            "client_order_id": o.client_order_id,
            "symbol": o.symbol,
            "side": _v(o.side),
            "type": _v(o.order_type or o.type),
            "order_class": _v(o.order_class),
            "qty": _f(o.qty),
            "notional": _f(o.notional),
            "filled_qty": _f(o.filled_qty),
            "filled_avg_price": _f(o.filled_avg_price),
            "limit_price": _f(o.limit_price),
            "stop_price": _f(o.stop_price),
            "status": _v(o.status),
            "time_in_force": _v(o.time_in_force),
            "submitted_at": _iso(o.submitted_at),
            "filled_at": _iso(o.filled_at),
        }

    def portfolio_history(self, period: str = "1M", timeframe: Optional[str] = None) -> dict:
        params: dict[str, Any] = {"period": period}
        if timeframe:
            params["timeframe"] = timeframe
        raw = self.trading.get("/account/portfolio/history", params)
        points = [
            {"t": t, "equity": e}
            for t, e in zip(raw.get("timestamp") or [], raw.get("equity") or [])
            if e is not None
        ]
        return {"points": points, "base_value": raw.get("base_value"), "timeframe": raw.get("timeframe")}

    def bars(self, symbols: list[str], timeframe: str, bars_needed: int) -> dict[str, list[Candle]]:
        if not symbols:
            return {}
        tf = TIMEFRAMES[timeframe][0]
        req = StockBarsRequest(
            symbol_or_symbols=symbols,
            timeframe=tf,
            start=lookback_start(timeframe, bars_needed),
            feed=self.feed,
            adjustment=Adjustment.SPLIT,
        )
        barset = self.data.get_stock_bars(req)
        out: dict[str, list[Candle]] = {}
        for sym in symbols:
            rows = barset.data.get(sym, []) if hasattr(barset, "data") else []
            candles = [Candle(b.timestamp, b.open, b.high, b.low, b.close, b.volume) for b in rows]
            out[sym] = drop_incomplete(candles, timeframe)
        return out

    def latest_prices(self, symbols: list[str]) -> dict[str, float]:
        if not symbols:
            return {}
        res = self.data.get_stock_latest_trade(
            StockLatestTradeRequest(symbol_or_symbols=symbols, feed=self.feed)
        )
        return {sym: float(t.price) for sym, t in res.items()}

    # --------------------------------------------------------------- writes
    def buy(
        self,
        symbol: str,
        qty: int,
        take_profit: Optional[float],
        stop_loss: Optional[float],
        client_order_id: Optional[str] = None,
    ) -> dict:
        """Market buy, with a server-side bracket (TP + SL) when prices are given.
        Brackets are GTC so protection survives overnight even if the bot is down."""
        kwargs: dict[str, Any] = dict(
            symbol=symbol,
            qty=qty,
            side=OrderSide.BUY,
            client_order_id=client_order_id,
        )
        if take_profit and stop_loss:
            kwargs.update(
                time_in_force=TimeInForce.GTC,
                order_class=OrderClass.BRACKET,
                take_profit=TakeProfitRequest(limit_price=take_profit),
                stop_loss=StopLossRequest(stop_price=stop_loss),
            )
        elif stop_loss:
            kwargs.update(
                time_in_force=TimeInForce.GTC,
                order_class=OrderClass.OTO,
                stop_loss=StopLossRequest(stop_price=stop_loss),
            )
        else:
            kwargs.update(time_in_force=TimeInForce.DAY)
        order = self.trading.submit_order(order_data=MarketOrderRequest(**kwargs))
        return self._order(order)

    def exit_position(self, symbol: str) -> dict:
        """Cancel this symbol's open orders (e.g. bracket legs holding the shares),
        then liquidate the position."""
        for o in self.orders(status="open", limit=500, symbols=[symbol]):
            try:
                self.trading.cancel_order_by_id(o["id"])
            except Exception:
                pass
        last_err: Optional[Exception] = None
        for _ in range(10):  # cancels take a moment to release held qty
            try:
                return self._order(self.trading.close_position(symbol))
            except Exception as e:  # noqa: BLE001
                last_err = e
                time.sleep(0.5)
        raise RuntimeError(f"Could not close {symbol}: {last_err}")

    def close_all(self) -> int:
        res = self.trading.close_all_positions(cancel_orders=True)
        return len(res or [])

    def cancel_order(self, order_id: str) -> None:
        self.trading.cancel_order_by_id(order_id)

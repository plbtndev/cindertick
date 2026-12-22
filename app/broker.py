"""Thin wrapper over alpaca-py. Everything returned is plain, JSON-friendly data so
the rest of the app (and tests) never touch SDK models."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from alpaca.common.exceptions import APIError
from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, StockLatestTradeRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderClass, OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import (
    ClosePositionRequest,
    GetOrdersRequest,
    LimitOrderRequest,
    MarketOrderRequest,
    StopLossRequest,
    StopOrderRequest,
    TakeProfitRequest,
)
from requests.adapters import HTTPAdapter

# UI-selectable bar timeframes -> (alpaca TimeFrame, minutes per bar)
TIMEFRAMES: dict[str, tuple[TimeFrame, int]] = {
    "5Min": (TimeFrame(5, TimeFrameUnit.Minute), 5),
    "15Min": (TimeFrame(15, TimeFrameUnit.Minute), 15),
    "30Min": (TimeFrame(30, TimeFrameUnit.Minute), 30),
    "1Hour": (TimeFrame(1, TimeFrameUnit.Hour), 60),
    "1Day": (TimeFrame(1, TimeFrameUnit.Day), 1440),
}


# (connect, read) seconds. alpaca-py sets no timeout, so a stalled connection
# would otherwise hang a trading cycle forever.
HTTP_TIMEOUT = (5, 20)
# Ignore "latest" trades older than this when sizing an order.
MAX_PRICE_AGE = timedelta(minutes=15)
CLOSE_ATTEMPTS = 10
CLOSE_RETRY_SECONDS = 0.5
# How far back an order can have been placed and still fill now. Alpaca cancels orders
# after 90 days: https://docs.alpaca.markets/us/docs/orders-at-alpaca
ORDER_LIFETIME = timedelta(days=100)
# Orders read at once (Alpaca's maximum), and how often, to get all of those.
HISTORY_PAGE = 500
HISTORY_PAGES = 40
# How far Alpaca's position list may be behind its orders.
READ_MARGIN = timedelta(seconds=60)
# An order in one of these states will never trade again.
ENDED = {"filled", "canceled", "expired", "rejected", "replaced"}


class OrderRejected(RuntimeError):
    """The order definitely does not exist at Alpaca."""


class OrderUncertain(RuntimeError):
    """The order may or may not have reached Alpaca (timeout, gateway error)."""


class ExitFailed(RuntimeError):
    """A position could not be closed. `unprotected` is True when its stop-loss
    and take-profit could not be confirmed either. `selling` is True when its stop
    covers only a part, because an order is still selling the rest."""

    def __init__(self, message: str, unprotected: bool, selling: bool = False):
        super().__init__(message)
        self.unprotected = unprotected
        self.selling = selling


class OtherShares(RuntimeError):
    """The position may contain shares that nobody asked us to sell. Nothing was done."""


class _TimeoutAdapter(HTTPAdapter):
    def send(self, request, *args, **kwargs):
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = HTTP_TIMEOUT
        return super().send(request, *args, **kwargs)


def _with_timeouts(client: Any) -> Any:
    client._session.mount("https://", _TimeoutAdapter())
    return client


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
        self.trading = _with_timeouts(TradingClient(api_key, secret_key, paper=paper))
        self.data = _with_timeouts(StockHistoricalDataClient(api_key, secret_key))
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

    def find_order(self, client_order_id: str) -> Optional[dict]:
        """Look an order up by our own id. None means Alpaca has no such order."""
        try:
            return self._order(self.trading.get_order_by_client_id(client_order_id))
        except APIError as e:
            if e.status_code == 404:
                return None
            raise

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
            # no fills after this; None while the order is open
            "ended_at": _iso(
                max(filter(None, (o.filled_at, o.canceled_at, o.expired_at, o.replaced_at, o.failed_at)), default=None)
            ),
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
        cutoff = datetime.now(timezone.utc) - MAX_PRICE_AGE
        return {sym: float(t.price) for sym, t in res.items() if t.timestamp >= cutoff}

    # --------------------------------------------------------------- writes
    def buy(
        self,
        symbol: str,
        qty: int,
        take_profit: Optional[float],
        stop_loss: Optional[float],
        client_order_id: str,
    ) -> dict:
        """Market buy with whichever protective legs are given. The legs are GTC and
        held by Alpaca, so they survive overnight even if the bot is down.

        Raises OrderRejected if the order does not exist, OrderUncertain if it might."""
        kwargs: dict[str, Any] = dict(
            symbol=symbol,
            qty=qty,
            side=OrderSide.BUY,
            client_order_id=client_order_id,
            time_in_force=TimeInForce.DAY,
        )
        if take_profit is not None:
            kwargs["take_profit"] = TakeProfitRequest(limit_price=take_profit)
        if stop_loss is not None:
            kwargs["stop_loss"] = StopLossRequest(stop_price=stop_loss)
        legs = (take_profit is not None) + (stop_loss is not None)
        if legs:
            kwargs["time_in_force"] = TimeInForce.GTC
            kwargs["order_class"] = OrderClass.BRACKET if legs == 2 else OrderClass.OTO
        request = MarketOrderRequest(**kwargs)
        try:
            return self._order(self.trading.submit_order(order_data=request))
        except Exception as e:  # noqa: BLE001
            # The SDK itself retries after a 504, so even a "duplicate id" rejection
            # can mean the first attempt was accepted. Ask Alpaca what really exists.
            try:
                found = self.find_order(client_order_id)
            except Exception:  # noqa: BLE001
                raise OrderUncertain(f"{symbol}: {e}") from e
            if found:
                return found
            if isinstance(e, APIError) and e.status_code is not None and 400 <= e.status_code < 500:
                raise OrderRejected(str(e)) from e
            raise OrderUncertain(f"{symbol}: {e}") from e

    def exit_position(self, symbol: str, only: Optional[float] = None) -> dict:
        """Cancel this symbol's open orders (bracket legs hold the shares), then
        liquidate. If that fails, put the cancelled protection back.

        `only` is for shares of one buy that came late. Never sells more than that, and
        raises OtherShares if more are held or another buy is open."""
        orders = self._open_orders_with_legs(symbol)
        position = self._position(symbol)
        closing = [o for o in orders if position and self._closes(o, position)]
        if position and closing and self._remaining(closing) >= abs(position["qty"] or 0):
            return closing[0]  # already being closed: don't cancel that and start over
        buys = [o for o in orders if o["side"] == "buy"]
        if only is not None and (buys or (position and position["qty"] > only)):
            raise OtherShares(symbol)
        rest = [o for o in orders if o not in buys]
        self._cancel(buys)
        if buys and not self._wait_for_buys(symbol):
            # More shares may arrive after the sale. If there is a stop-loss, keep it and
            # stop here; without any, selling now is the safer choice.
            had_stop = self._covered(rest, need_stop=True) > 0
            try:  # the buy may have delivered more while we waited
                rest = [o for o in self._open_orders_with_legs(symbol) if o["side"] != "buy"]
                position = self._position(symbol)
            except Exception as e:  # noqa: BLE001
                if had_stop or self._covered(rest, need_stop=True) > 0:
                    raise ExitFailed(
                        f"Could not close {symbol}: a buy order is still being cancelled, and Alpaca can't be asked what "
                        f"its stop-loss covers ({e}). Check this position in Alpaca now.",
                        unprotected=True,
                    ) from e
            covered = self._covered(rest, need_stop=True)
            if position and covered > 0:
                partly = covered < (position["qty"] or 0)
                raise ExitFailed(
                    f"Could not close {symbol} yet: a buy order is still being cancelled. Its stop-loss is still in place"
                    + (f", but only for {covered:g} of {position['qty']:g} shares" if partly else "")
                    + ". Try again in a moment.",
                    unprotected=partly,
                )
        self._cancel(rest)
        return self._close_or_protect(symbol, orders, only)

    def close_all(self) -> dict:
        """Cancel every order and liquidate every position.

        submitted:   symbols that are gone or have a closing order for all shares
        failed:      symbol -> why it is not
        unprotected: failed symbols that also lost their stop-loss
        unconfirmed: set when Alpaca couldn't be asked how things ended up"""
        submitted: set[str] = set()
        failed: dict[str, str] = {}
        unprotected: list[str] = []
        unconfirmed: Optional[str] = None
        before: list[dict] = []
        try:
            before = self._open_orders_with_legs()
        except Exception:  # noqa: BLE001
            pass  # never let bookkeeping block the panic button
        # Explicit, because there may be pending buys but no positions yet.
        try:
            self.trading.cancel_orders()
        except Exception:  # noqa: BLE001
            pass  # whatever is left is reported below
        self._wait_for_buys()  # the panic button sells either way; late shares are sold after
        try:
            for r in self.trading.close_all_positions(cancel_orders=True) or []:
                if r.symbol and r.status is not None and 200 <= r.status < 300:
                    submitted.add(r.symbol)
        except Exception:  # noqa: BLE001
            pass  # fall through to closing one by one
        # Alpaca's time, as its order times are, read once the sales are sent. Buys from a
        # minute before count too: the position list may not show their shares yet.
        began = self._now()
        started = began - READ_MARGIN if began else None

        def settled(read: Callable[[], list[dict]]) -> list[dict]:
            """What `read` still finds once cancellations and fills have had time to come
            through. Alpaca updates its orders and its positions separately: a sale can
            show as filled while its position is still listed for a moment."""
            left: list[dict] = []
            for _ in range(CLOSE_ATTEMPTS):
                left = read()
                if not left:
                    break
                time.sleep(CLOSE_RETRY_SECONDS)
            return left

        def open_orders() -> list[dict]:
            """Open orders other than the ones closing positions."""
            orders = self._open_orders_with_legs()
            held = {p["symbol"]: p for p in self.positions()} if orders else {}
            return [o for o in orders if o["symbol"] not in held or not self._closes(o, held[o["symbol"]])]

        try:
            # A buy can still fill until its cancellation is final, so wait for that
            # before looking at positions. Otherwise its shares could be missed.
            settled(open_orders)
            seen: dict[str, dict] = {}  # positions that failed to close, as they were
            unsold = self._not_closing()
            read_at = self._now()  # after the read: a sale it may not show must not count
            for p in unsold:
                sym = p["symbol"]
                seen[sym] = p
                try:
                    self._close_or_protect(sym, [o for o in before if o["symbol"] == sym])
                    submitted.add(sym)
                except ExitFailed as e:
                    failed[sym] = str(e)
                    if e.unprotected:
                        unprotected.append(sym)
            tried = set(failed)
            for o in settled(open_orders):  # a failed symbol keeps its own message
                failed.setdefault(o["symbol"], f"A {o['side']} order is still open")
            last: list[dict] = []

            def not_closing() -> list[dict]:
                last[:] = self._not_closing()
                return last

            try:
                left = {p["symbol"] for p in settled(not_closing)}
            except Exception:
                for p in last:  # what Alpaca did answer is still true
                    failed.setdefault(p["symbol"], "The position is still open")
                raise
            for sym in left:  # noted before the next question to Alpaca, which may fail
                failed.setdefault(sym, "The position is still open")
            unproven: set[str] = set()
            if tried - left:
                # Sold after all? An order may have ended during the wait, so ask again.
                # Orders first: a buy that fills in between then shows as a position.
                busy = {o["symbol"] for o in open_orders()}
                held = self.positions()
                orders = self._open_orders_with_legs() if held else []
                busy |= {
                    p["symbol"]
                    for p in held
                    if self._remaining([o for o in orders if o["symbol"] == p["symbol"] and self._closes(o, p)])
                    < abs(p["qty"] or 0)
                }
                proven: set[str] = set()
                for sym in tried - left - busy:
                    # What the list shows proves little: it may lag behind, also for shares that
                    # just arrived. Only sales, or orders selling the rest, of all the shares and
                    # of any bought since, do. Without Alpaca's time, nothing can be timed.
                    p = seen[sym]
                    closing = [o for o in orders if o["symbol"] == sym and self._closes(o, p)]
                    sold = None
                    if started and read_at:
                        sold = self._sold_since(p, read_at, started, {o["id"] for o in closing})
                    if sold is not None and self._remaining(closing) + sold >= abs(p["qty"] or 0):
                        proven.add(sym)
                    else:
                        unproven.add(sym)
                for sym in proven:  # only once all are decided, as a read above may fail
                    del failed[sym]
                    submitted.add(sym)
                unprotected = [sym for sym in unprotected if sym in failed]
            if failed:
                # Only a look at the shares lifts a warning. Unlisted ones can't be looked at.
                exposed, listed = self._exposure()
                kept = {sym for sym in unprotected if sym not in listed} | (unproven & set(unprotected))
                unprotected = sorted((exposed | kept) & set(failed))
            for sym in unprotected:
                # The orders cancelled above took its stop-loss with them, or what was put
                # back covers only a part. The red warning shows just this text, so name it.
                failed[sym] = (
                    f"{failed[sym].rstrip('.')}. {sym} is not fully covered by a stop-loss. "
                    "Close it in the app or Alpaca."
                )
        except Exception as e:  # noqa: BLE001
            unconfirmed = str(e) or type(e).__name__
        return {
            "submitted": sorted(submitted - set(failed)),
            "failed": failed,
            "unprotected": [sym for sym in unprotected if sym in failed],  # each is looked up there
            "unconfirmed": unconfirmed,
        }

    def _now(self) -> Optional[datetime]:
        """Alpaca's time, which its order times use. None if it can't be read."""
        try:
            return self.trading.get_clock().timestamp
        except Exception:  # noqa: BLE001
            return None

    def _sold_since(self, position: dict, sold_after: datetime, bought_after: datetime, counted: set[str]) -> float:
        """Shares of this position sold (bought back, for a short) since it was read, minus
        any added since `bought_after`. Every doubt counts against a sale: only ended sales
        placed after `sold_after` count, as an order's filled shares have no times and some
        may have sold before. Buys count from earlier and with all their shares, even if
        some came before. Sales in `counted` are skipped: they were already counted as open,
        and may have filled since. Too few only keeps a warning longer."""
        closing = "buy" if position["side"] == "short" else "sell"
        orders, _ = self._history(position["symbol"], "", bought_after - ORDER_LIFETIME)
        net = 0.0
        for o in orders:
            qty = o["filled_qty"] or 0
            ended = datetime.fromisoformat(o["ended_at"]) if o["ended_at"] and o["status"] in ENDED else None
            if o["side"] == closing:
                if o["id"] in counted:
                    continue
                placed = datetime.fromisoformat(o["submitted_at"]) if o["submitted_at"] else None
                net += qty if ended and placed and placed >= sold_after else 0
            elif ended is None or ended >= bought_after:
                net -= qty
        return net

    def cancel_order(self, order_id: str) -> None:
        self.trading.cancel_order_by_id(order_id)

    def end_order(self, client_order_id: str) -> Optional[dict]:
        """Cancel what is left of an order and wait for its final state. The caller
        must check the status: Alpaca may need longer than we wait."""
        order = self.find_order(client_order_id)
        if order is None or order["status"] in ENDED:
            return order
        try:
            self.trading.cancel_order_by_id(order["id"])
        except Exception:  # noqa: BLE001
            pass  # it may have just filled; the lookup below tells
        for _ in range(CLOSE_ATTEMPTS):
            order = self.find_order(client_order_id)
            if order is None or order["status"] in ENDED:
                break
            time.sleep(CLOSE_RETRY_SECONDS)
        return order

    def protect(
        self, symbol: str, qty: float, take_profit: Optional[float], stop_loss: Optional[float], buy_id: str
    ) -> bool:
        """Place exits for the shares of one buy. Alpaca only activates a bracket's legs
        once the whole entry has filled, so a partial fill needs its own. Safe to repeat:
        the exits carry the buy's id, so they aren't confused with yours.
        False if the position isn't there (yet). Raises ExitFailed if placing them fails.
        A fraction of a share can't be covered: check `stop_protected` afterwards."""
        if take_profit is None and stop_loss is None:
            return True
        try:
            position = self._position(symbol)
            if position is None:
                return False
            orders = self._open_orders_with_legs(symbol)
            tag = f"{buy_id}-exit-"
            own = self._covered([o for o in orders if (o["root_id"] or "").startswith(tag)], stop_loss is not None)
            free = position["qty"] - self._covered(orders, stop_loss is not None)
            missing = int(min(qty - own, free))
            if missing >= 1:
                self._place_exits(symbol, missing, take_profit, stop_loss, tag)
            return True
        except Exception as e:  # noqa: BLE001
            raise ExitFailed(
                f"{symbol}: could not place its stop-loss/take-profit ({e}). Check this position in Alpaca now.",
                unprotected=True,
            ) from e

    def stop_protected(self) -> set[str]:
        """Held symbols whose shares are all covered by a working stop order."""
        orders = self._open_orders_with_legs()
        return {
            p["symbol"]
            for p in self.positions()
            if self._covers([o for o in orders if o["symbol"] == p["symbol"]], p, need_stop=True)
        }

    def trades_since(self, buy: dict, since: Optional[str] = None) -> dict:
        """What has been traded in this symbol since a buy of ours, going by all orders.
        All times are Alpaca's. `since` is when the position was read before the buy.

        net:           shares bought minus sold. Added to what was held before, it tells
                       what the position must be by now.
        sold:          how many of the buy's own shares seem to be sold: by its exits, or
                       by orders placed once it had ended. Those may be of other shares.
        others_bought: another buy has filled or is still open, so shares that are held
                       now may not be this buy's"""
        placed = datetime.fromisoformat(buy["submitted_at"])
        ended = datetime.fromisoformat(buy["ended_at"]) if buy["ended_at"] else None
        start = (datetime.fromisoformat(since) if since else placed) - READ_MARGIN
        orders, own = self._history(buy["symbol"], buy["id"], start - ORDER_LIFETIME)
        net, sold, others_bought = buy["filled_qty"] or 0.0, 0.0, False
        for o in orders:
            is_buy = o["side"] == "buy"
            if is_buy and o["status"] not in ENDED:
                others_bought = True
            qty = o["filled_qty"] or 0
            last = o["ended_at"] or (o["submitted_at"] if o["status"] in ENDED else None)
            at = datetime.fromisoformat(last) if last else None
            if not qty or (at and at < start):
                continue
            if is_buy:
                net, others_bought = net + qty, True
                continue
            # A sale between reading the position and the buy may be part of what was read.
            # Leaving it out can only make us look longer, never let go too early.
            if at is None or at >= placed:
                net -= qty
            if o["id"] in own or (ended and o["submitted_at"] and datetime.fromisoformat(o["submitted_at"]) > ended):
                sold += qty
        return {"net": net, "sold": sold, "others_bought": others_bought}

    def _history(self, symbol: str, buy_id: str, after: datetime) -> tuple[list[dict], set[str]]:
        """All orders of a symbol placed since `after` except one buy, each once, and the
        ids of that buy's exits. Raises if they can't all be read: half of them prove nothing."""
        orders: dict[str, dict] = {}
        own: set[str] = set()
        until: Optional[datetime] = None
        for _ in range(HISTORY_PAGES):
            page = self.trading.get_orders(
                filter=GetOrdersRequest(
                    status=QueryOrderStatus.ALL,
                    limit=HISTORY_PAGE,
                    nested=True,
                    symbols=[symbol],
                    after=after,
                    until=until,
                )
            )
            stack = [(o, str(o.id)) for o in page]
            while stack:
                o, root = stack.pop()
                stack.extend((leg, root) for leg in o.legs or [])
                orders[str(o.id)] = self._order(o)
                if root == buy_id:
                    own.add(str(o.id))
            if len(page) < HISTORY_PAGE:
                orders.pop(buy_id, None)
                return list(orders.values()), own
            # Newest first, so go on from the oldest. Overlap a little: ids are unique.
            until = min(o.submitted_at for o in page if o.submitted_at) + timedelta(milliseconds=1)
        raise RuntimeError(f"too many {symbol} orders to check")

    def exposed(self) -> set[str]:
        """Held symbols with shares that are neither being sold nor covered by a stop."""
        return self._exposure()[0]

    def _exposure(self) -> tuple[set[str], set[str]]:
        """Exposed symbols, and all the symbols that were looked at."""
        orders = self._open_orders_with_legs()
        out, held = set(), self.positions()
        for p in held:
            own = [o for o in orders if o["symbol"] == p["symbol"]]
            selling = self._remaining([o for o in own if self._closes(o, p)])
            if selling + self._covered(own, need_stop=True) < abs(p["qty"] or 0):
                out.add(p["symbol"])
        return out, {p["symbol"] for p in held}

    def unclosed(self) -> set[str]:
        """Held symbols without a working order that closes all of their shares."""
        return {p["symbol"] for p in self._not_closing()}

    # ----------------------------------------------------- exit and recovery
    def _cancel(self, orders: list[dict]) -> None:
        for o in orders:
            try:
                self.trading.cancel_order_by_id(o["id"])
            except Exception:  # noqa: BLE001
                pass  # already filled/cancelled, or the close that follows will fail and recover

    def _wait_for_buys(self, symbol: Optional[str] = None) -> bool:
        """Give cancelled buys a moment to end, so that a sale placed after this includes
        their last share. False if that couldn't be confirmed."""
        try:
            for _ in range(CLOSE_ATTEMPTS):
                if not any(o["side"] == "buy" for o in self._open_orders_with_legs(symbol)):
                    return True
                time.sleep(CLOSE_RETRY_SECONDS)
        except Exception:  # noqa: BLE001
            pass
        return False

    def _open_orders_with_legs(self, symbol: Optional[str] = None) -> list[dict]:
        """Open orders including nested legs: a bracket's stop-loss waits in the
        "held" state under its take-profit and may not be listed on its own."""
        req = GetOrdersRequest(
            status=QueryOrderStatus.OPEN, limit=500, nested=True, symbols=[symbol] if symbol else None
        )
        out: dict[str, dict] = {}
        stack = [(o, False, o.client_order_id) for o in self.trading.get_orders(filter=req)]
        while stack:
            o, inactive, root_id = stack.pop()
            d = self._order(o)
            # The exits of a buy that hasn't completely filled don't protect anything yet.
            # Only the order we sent carries our id; its legs get one from Alpaca.
            out[d["id"]] = {**d, "inactive": inactive, "root_id": root_id}
            waiting = inactive or (d["side"] == "buy" and d["status"] != "filled")
            stack.extend((leg, waiting, root_id) for leg in o.legs or [])
        return [o for o in out.values() if o["status"] not in ENDED]

    def _position(self, symbol: str) -> Optional[dict]:
        return next((p for p in self.positions() if p["symbol"] == symbol), None)

    @staticmethod
    def _closes(order: dict, position: dict) -> bool:
        side = "buy" if position["side"] == "short" else "sell"
        return order["type"] == "market" and order["side"] == side and order["status"] != "pending_cancel"

    @staticmethod
    def _remaining(orders: list[dict]) -> float:
        return sum((o["qty"] or 0) - (o["filled_qty"] or 0) for o in orders)

    def _covers(self, orders: list[dict], position: dict, need_stop: bool, whole: bool = False) -> bool:
        """Do working exits cover the whole position? `whole` ignores a fraction of a
        share, which GTC exits can't cover."""
        covered = self._covered(orders, need_stop)
        held = position["qty"] or 0
        return covered > 0 and covered >= (int(held) if whole else held)

    def _covered(self, orders: list[dict], need_stop: bool) -> float:
        """Shares covered by working exits. An order being cancelled doesn't count."""
        price = "stop_price" if need_stop else "limit_price"
        return self._remaining(
            [
                o
                for o in orders
                if o["side"] == "sell"
                and o[price] is not None
                and o["status"] != "pending_cancel"
                and not o["inactive"]
            ]
        )

    def _not_closing(self) -> list[dict]:
        """Positions without market orders that close all of their shares."""
        positions = self.positions()
        orders = self._open_orders_with_legs() if positions else []
        return [
            p
            for p in positions
            if self._remaining([o for o in orders if o["symbol"] == p["symbol"] and self._closes(o, p)])
            < abs(p["qty"] or 0)
        ]

    def _close_or_protect(self, symbol: str, cancelled: list[dict], only: Optional[float] = None) -> dict:
        last_err: Optional[Exception] = None
        options = ClosePositionRequest(qty=f"{only:.9f}".rstrip("0").rstrip(".")) if only is not None else None
        for _ in range(CLOSE_ATTEMPTS):  # cancels take a moment to release held qty
            try:
                return self._order(self.trading.close_position(symbol, options))
            except Exception as e:  # noqa: BLE001
                last_err = e
                if not isinstance(e, APIError) or e.status_code == 404:
                    break  # no answer (it may have worked) or nothing to close
                time.sleep(CLOSE_RETRY_SECONDS)
        try:
            return self._recover(symbol, cancelled, last_err)
        except ExitFailed:
            raise
        except Exception as e:  # noqa: BLE001
            raise ExitFailed(
                f"Could not close {symbol} ({last_err}) and could not restore its stop-loss/take-profit ({e}). "
                "Check this position in Alpaca now.",
                unprotected=True,
            ) from e

    def _recover(self, symbol: str, cancelled: list[dict], cause: Optional[Exception]) -> dict:
        """After a failed close, find out where things stand and re-protect."""
        position = self._position(symbol)
        if position is None:
            return {"symbol": symbol, "status": "no_position"}
        exits: list[dict] = []
        closing: list[dict] = []
        for _ in range(CLOSE_ATTEMPTS):  # an order being cancelled is neither protection nor gone
            exits = self._open_orders_with_legs(symbol)
            closing = [o for o in exits if self._closes(o, position)]
            if closing and self._remaining(closing) >= abs(position["qty"] or 0):
                return closing[0]  # the close did reach Alpaca
            if not any(o["status"] == "pending_cancel" for o in exits):
                break
            time.sleep(CLOSE_RETRY_SECONDS)
        else:
            raise RuntimeError("its orders are still being cancelled")
        # A market sell for only some of the shares stays; the others need protection.
        exits = [o for o in exits if o not in closing]
        position = {**position, "qty": (position["qty"] or 0) - self._remaining(closing)}
        old = [o for o in cancelled if o["side"] == "sell"]
        stops = [o["stop_price"] for o in old if o["stop_price"] is not None]
        limits = [o["limit_price"] for o in old if o["type"] == "limit" and o["limit_price"] is not None]
        if position["side"] == "short" or (not stops and not limits):
            raise ExitFailed(f"Could not close {symbol}: {cause}. It has no stop-loss or take-profit.", unprotected=True)
        fraction = (position["qty"] or 0) % 1
        selling = bool(closing and stops)
        rest = f" {fraction:g} share is not covered: exits only work for whole shares." if fraction else ""
        if self._covers(exits, position, need_stop=bool(stops), whole=True):
            raise ExitFailed(
                f"Could not close {symbol}: {cause}. Its protection is still in place.{rest}",
                unprotected=bool(rest),
                selling=selling,
            )
        for o in exits:  # leftovers that don't cover the position hold the shares we need
            if o["side"] == "sell":
                self.trading.cancel_order_by_id(o["id"])
        # With several old brackets, keep the tightest stop and nearest target.
        self._place_exits(
            symbol, int(position["qty"] or 0), min(limits) if limits else None, max(stops) if stops else None
        )
        raise ExitFailed(
            f"Could not close {symbol}: {cause}. Its stop-loss/take-profit was put back.{rest}",
            unprotected=bool(rest),
            selling=selling,
        )

    def _place_exits(
        self, symbol: str, qty: int, take_profit: Optional[float], stop_loss: Optional[float], tag: str = "exit-"
    ) -> None:
        if qty < 1:  # GTC exits need whole shares
            raise RuntimeError("less than one whole share held")
        client_id = f"{tag}{uuid.uuid4().hex}"  # the same for every attempt, so it can't be placed twice
        common: dict[str, Any] = dict(
            symbol=symbol, qty=qty, side=OrderSide.SELL, time_in_force=TimeInForce.GTC, client_order_id=client_id
        )
        if stop_loss is not None and take_profit is not None:
            request: Any = LimitOrderRequest(
                **common,
                order_class=OrderClass.OCO,
                take_profit=TakeProfitRequest(limit_price=take_profit),
                stop_loss=StopLossRequest(stop_price=stop_loss),
            )
        elif stop_loss is not None:
            request = StopOrderRequest(**common, stop_price=stop_loss)
        else:
            request = LimitOrderRequest(**common, limit_price=take_profit)
        for attempt in range(CLOSE_ATTEMPTS):  # again, held shares take a moment to free up
            try:
                self.trading.submit_order(order_data=request)
                return
            except Exception:  # noqa: BLE001
                # It may have been accepted without us hearing back.
                found = self.find_order(client_id)
                if found and found["status"] not in ENDED - {"filled"}:
                    return
                if attempt == CLOSE_ATTEMPTS - 1:
                    raise
                time.sleep(CLOSE_RETRY_SECONDS)

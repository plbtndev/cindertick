"""The trading loop: every N minutes, evaluate the strategy on each watchlist
symbol and place / exit orders subject to the risk rules."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from .config import Settings
from .risk import bracket_prices, daily_loss_breached, daily_pl_pct, position_qty
from .store import Store
from .strategies import get_strategy

log = logging.getLogger("bot.engine")


class BrokerUnavailable(RuntimeError):
    pass


def default_broker_factory(cfg: Settings):
    from .broker import Broker

    if not cfg.has_credentials:
        raise BrokerUnavailable("ALPACA_API_KEY / ALPACA_SECRET_KEY are not set")
    if cfg.live_misconfigured:
        raise BrokerUnavailable(
            "ALPACA_PAPER=false but ALLOW_LIVE_TRADING is not true. "
            "Set both to trade real money, or set ALPACA_PAPER=true."
        )
    return Broker(cfg.alpaca_api_key, cfg.alpaca_secret_key, paper=not cfg.live, feed=cfg.alpaca_data_feed)


class Engine:
    def __init__(self, store: Store, cfg: Settings, broker_factory: Optional[Callable[[Settings], Any]] = None):
        self.store = store
        self.cfg = cfg
        self._factory = broker_factory or default_broker_factory
        self._broker: Any = None
        self._cycle_lock = threading.Lock()
        self._wake: Optional[asyncio.Event] = None
        self._task: Optional[asyncio.Task] = None
        self._seen_signals: set[tuple] = set()
        self._halt_logged_day: Optional[str] = None
        self.signals: dict[str, dict] = {}
        self.state: dict[str, Any] = {
            "last_run": None,
            "next_run": None,
            "last_error": None,
            "last_summary": None,
            "market_open": None,
            "halted": False,
            "busy": False,
        }

    # ------------------------------------------------------------ broker
    @property
    def broker(self):
        if self._broker is None:
            self._broker = self._factory(self.cfg)
        return self._broker

    def broker_error(self) -> Optional[str]:
        try:
            self.broker
            return None
        except Exception as e:  # noqa: BLE001
            return str(e)

    # -------------------------------------------------------------- loop
    async def start(self) -> None:
        self._wake = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="trading-loop")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    def poke(self) -> None:
        """Wake the loop now (e.g. after settings change)."""
        if self._wake:
            self._wake.set()

    async def _loop(self) -> None:
        assert self._wake is not None
        while True:
            s = self.store.bot_settings()
            if s.enabled:
                await self.run_cycle()
            delay = s.interval_minutes * 60
            self.state["next_run"] = time.time() + delay if s.enabled else None
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    async def run_cycle(self, manual: bool = False) -> dict:
        return await asyncio.to_thread(self.cycle, manual)

    # ------------------------------------------------------------- cycle
    def cycle(self, manual: bool = False) -> dict:
        if not self._cycle_lock.acquire(blocking=False):
            return {"skipped": "a cycle is already running"}
        self.state["busy"] = True
        try:
            summary = self._cycle(manual)
            self.state["last_error"] = None
            return summary
        except Exception as e:  # noqa: BLE001
            log.exception("cycle failed")
            msg = f"{type(e).__name__}: {e}"
            self.state["last_error"] = msg
            self.store.log("error", f"Cycle failed: {msg}", level="error")
            return {"error": msg}
        finally:
            self.state["last_run"] = time.time()
            self.state["busy"] = False
            self._cycle_lock.release()

    def _cycle(self, manual: bool) -> dict:
        s = self.store.bot_settings()
        b = self.broker
        now = time.time()
        dry_run = not s.enabled
        summary: dict[str, Any] = {"dry_run": dry_run, "orders": [], "exits": [], "notes": []}

        clock = b.clock()
        market_open = clock["is_open"]
        self.state["market_open"] = market_open
        if not market_open and not manual:
            summary["notes"].append("Market closed")
            self.state["last_summary"] = "Market closed — waiting for open"
            return summary

        acct = b.account()
        blocked = acct["trading_blocked"] or acct["account_blocked"]
        halted = daily_loss_breached(acct["equity"], acct["last_equity"], s.max_daily_loss_pct)
        self.state["halted"] = halted
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if halted and self._halt_logged_day != today:
            self._halt_logged_day = today
            self.store.log(
                "risk",
                f"Daily loss limit hit ({daily_pl_pct(acct['equity'], acct['last_equity']):.2f}%). "
                "No new entries until tomorrow.",
                level="warn",
            )

        may_trade = market_open and not dry_run and not blocked
        entries_allowed = may_trade and not halted

        strat = get_strategy(s.strategy)
        params = strat.resolve(s.strategy_params.get(strat.key))
        positions = {p["symbol"]: p for p in b.positions() if p["side"] == "long" and (p["qty"] or 0) > 0}
        open_orders = b.orders(status="open", limit=500)
        pending_buys = {o["symbol"] for o in open_orders if o["side"] == "buy"}
        bars = b.bars(s.watchlist, s.timeframe, strat.min_bars(params) + 5)
        cooldowns: dict[str, float] = self.store.get_json("cooldowns", {}) or {}

        candidates: list[str] = []
        last_close: dict[str, float] = {}
        signals: dict[str, dict] = {}

        for sym in s.watchlist:
            candles = bars.get(sym) or []
            rec: dict[str, Any] = {"symbol": sym, "held": sym in positions, "price": None, "bar_time": None}
            if not candles:
                rec.update(action="hold", reason="No bar data", indicators={}, note="")
                signals[sym] = rec
                continue
            closes = [c.c for c in candles]
            sig = strat.evaluate(closes, [c.h for c in candles], [c.l for c in candles], params)
            last_close[sym] = closes[-1]
            rec.update(
                action=sig.action,
                reason=sig.reason,
                indicators=sig.indicators,
                price=closes[-1],
                bar_time=candles[-1].t.isoformat(),
                note="",
            )
            signals[sym] = rec

            if sig.action != "hold":
                key = (sym, sig.action, rec["bar_time"])
                if key not in self._seen_signals:
                    self._seen_signals.add(key)
                    self.store.log("signal", f"{sig.action.upper()} {sym}: {sig.reason}", symbol=sym, data=sig.indicators)

            held = sym in positions
            if sig.action == "sell" and held:
                if not may_trade:
                    rec["note"] = self._why_not(market_open, dry_run, blocked)
                    continue
                try:
                    order = b.exit_position(sym)
                    cooldowns[sym] = now
                    rec["note"] = "Exit order sent"
                    summary["exits"].append(sym)
                    pl = positions[sym].get("unrealized_pl")
                    self.store.log(
                        "trade",
                        f"SELL {sym} x{positions[sym]['qty']:g} — {sig.reason}"
                        + (f" (P/L ${pl:,.2f})" if pl is not None else ""),
                        symbol=sym,
                        data=order,
                    )
                except Exception as e:  # noqa: BLE001
                    rec["note"] = f"Exit failed: {e}"
                    self.store.log("error", f"Exit {sym} failed: {e}", level="error", symbol=sym)
            elif sig.action == "buy":
                if held:
                    rec["note"] = "Already holding"
                elif sym in pending_buys:
                    rec["note"] = "Buy order pending"
                else:
                    candidates.append(sym)

        # ---- entries
        if candidates:
            slots = s.max_positions - len(positions) - len(pending_buys - set(positions))
            if not entries_allowed:
                why = "Daily loss limit hit" if (may_trade and halted) else self._why_not(market_open, dry_run, blocked)
                for sym in candidates:
                    signals[sym]["note"] = why
            else:
                try:
                    prices = b.latest_prices(candidates)
                except Exception:  # noqa: BLE001
                    prices = {}
                buying_power = acct["buying_power"]
                for sym in candidates:
                    rec = signals[sym]
                    cd_left = s.cooldown_minutes * 60 - (now - cooldowns.get(sym, 0))
                    if cd_left > 0:
                        rec["note"] = f"Cooldown ({int(cd_left // 60) + 1} min left)"
                        continue
                    if slots <= 0:
                        rec["note"] = f"Max positions ({s.max_positions}) reached"
                        continue
                    price = prices.get(sym) or last_close[sym]
                    qty = position_qty(acct["equity"], buying_power, price, s.position_size_pct)
                    if qty < 1:
                        rec["note"] = "Position size < 1 share"
                        continue
                    tp, sl = bracket_prices(price, s.stop_loss_pct, s.take_profit_pct)
                    try:
                        order = b.buy(sym, qty, tp, sl, client_order_id=f"bot-{sym}-{int(now)}")
                    except Exception as e:  # noqa: BLE001
                        rec["note"] = f"Order failed: {e}"
                        self.store.log("error", f"Buy {sym} failed: {e}", level="error", symbol=sym)
                        continue
                    slots -= 1
                    buying_power -= qty * price
                    cooldowns[sym] = now
                    rec["note"] = f"Bought {qty}"
                    summary["orders"].append(sym)
                    legs = []
                    if tp:
                        legs.append(f"TP ${tp:,.2f}")
                    if sl:
                        legs.append(f"SL ${sl:,.2f}")
                    self.store.log(
                        "trade",
                        f"BUY {sym} x{qty} @ ~${price:,.2f}" + (f" ({', '.join(legs)})" if legs else "") + f" — {signals[sym]['reason']}",
                        symbol=sym,
                        data=order,
                    )

        self.store.set_json("cooldowns", cooldowns)
        self.signals = signals
        # Keep the seen-signal set from growing forever.
        if len(self._seen_signals) > 5000:
            self._seen_signals.clear()

        buys, sells = len(summary["orders"]), len(summary["exits"])
        mode = "dry run" if dry_run else ("market closed" if not market_open else "live cycle")
        self.state["last_summary"] = (
            f"{mode}: {len(signals)} symbol{'s' * (len(signals) != 1)} scanned, "
            f"{buys} buy{'s' * (buys != 1)}, {sells} exit{'s' * (sells != 1)}"
        )
        self.store.log("cycle", self.state["last_summary"], level="debug")
        return summary

    @staticmethod
    def _why_not(market_open: bool, dry_run: bool, blocked: bool) -> str:
        if blocked:
            return "Account trading blocked"
        if dry_run:
            return "Auto-trading off (dry run)"
        if not market_open:
            return "Market closed"
        return ""

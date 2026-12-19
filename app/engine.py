"""The trading loop: every N minutes, evaluate the strategy on each watchlist
symbol and place / exit orders subject to the risk rules."""

from __future__ import annotations

import asyncio
import logging
import math
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from .broker import ENDED, ExitFailed, OrderRejected, OtherShares
from .config import Settings
from .risk import bracket_prices, daily_loss_breached, daily_pl_pct, position_qty
from .store import Store
from .strategies import get_strategy

log = logging.getLogger("bot.engine")


# While a buy or a close is unfinished, or a position is unprotected, look at it this
# often, even when trading is paused.
SETTLE_SECONDS = 30
# How long a buy may stay partly filled. Alpaca activates the stop-loss only once the
# whole order has filled, so after this the rest is cancelled and the shares protected.
PARTIAL_FILL_SECONDS = 60
# What the bot remembers about one Alpaca account.
ACCOUNT_KEYS = ("cooldowns", "pending_orders", "closing", "halt_day", "unprotected")
EVERYTHING = "*"  # in "closing": every position, whatever it turns out to be
# After this, a buy Alpaca doesn't know is shown to the user, who can look it up there.
ASK_ABOUT_BUY_SECONDS = 120


class BrokerUnavailable(RuntimeError):
    pass


class Conflict(RuntimeError):
    """What the user confirmed no longer matches the situation."""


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
        # Held around every order the bot or the user places, so that "pause" and
        # "close all" can wait for the one in flight and block the rest.
        self._trade_lock = threading.RLock()
        # Bumped on every stop. A cycle that started before the stop must not trade
        # after it, even if trading has been switched back on meanwhile.
        self._stop_epoch = 0
        # Held while the switch is written, so an enable request that was on its way
        # when the user stopped trading can't switch it back on.
        self._switch_lock = threading.Lock()
        self._closing_all = 0  # "close all" requests still running; no enabling meanwhile
        # "live:<number>" or "paper:<number>", once Alpaca has told us.
        self.account: Optional[str] = None
        self.drain_seconds = 30.0
        self._wake: Optional[asyncio.Event] = None
        self._loop_ref: Optional[asyncio.AbstractEventLoop] = None
        self._task: Optional[asyncio.Task] = None
        self._seen_signals: set[tuple] = set()
        self.signals: dict[str, dict] = {}
        self.state: dict[str, Any] = {
            "last_run": None,
            "next_run": None,
            "last_error": None,
            "last_summary": None,
            "market_open": None,
            "halted": False,
            "busy": False,
            # symbol -> message, for positions whose stop-loss could not be restored
            "unprotected": store.get_json("unprotected", {}) or {},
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
        self._loop_ref = asyncio.get_running_loop()
        self._task = asyncio.create_task(self._loop(), name="trading-loop")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    def poke(self) -> None:
        """Wake the loop now (e.g. after settings change). Called from worker threads,
        and asyncio.Event is not thread-safe."""
        if self._wake and self._loop_ref:
            self._loop_ref.call_soon_threadsafe(self._wake.set)

    async def _loop(self) -> None:
        assert self._wake is not None
        next_cycle = 0.0
        while True:
            s = self.store.bot_settings()
            if s.enabled and time.time() >= next_cycle:
                await self.run_cycle()
                next_cycle = time.time() + s.interval_minutes * 60
            elif self._unsettled():
                await asyncio.to_thread(self.settle)
            self.state["next_run"] = next_cycle if s.enabled else None
            delay = max(1.0, next_cycle - time.time()) if s.enabled else s.interval_minutes * 60
            if self._unsettled():
                delay = min(delay, SETTLE_SECONDS)
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
                next_cycle = 0.0  # woken on purpose: run straight away
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    async def run_cycle(self, manual: bool = False, dry_run: bool = False) -> dict:
        return await asyncio.to_thread(self.cycle, manual, dry_run)

    # ------------------------------------------------- switch and user actions
    @property
    def stop_epoch(self) -> int:
        with self._switch_lock:  # not while a stop is only half done
            return self._stop_epoch

    def set_enabled(self, enabled: bool, epoch: Optional[int] = None) -> bool:
        """False if trading was paused but an order is still being sent. `epoch` is
        `stop_epoch` from when the user asked to enable: any stop since then wins."""
        if enabled:
            epoch = self.stop_epoch if epoch is None else epoch
            if not self.verify_account(self.broker.account()):
                raise Conflict("The Alpaca account has changed. Check it, then confirm again.")
            with self._switch_lock:
                if self._closing_all:
                    raise Conflict("Close all is still running. Switch trading on again once it has finished.")
                if epoch != self._stop_epoch:
                    raise Conflict("Trading was stopped in the meantime. Switch it on again if you want to.")
                self.store.update_bot_settings(enabled=True)
            return True
        self._disable()
        # From here no new order can start. Wait for one already being sent, so
        # that "paused" means paused by the time the user sees it.
        if not self._trade_lock.acquire(timeout=self.drain_seconds):
            return False
        self._trade_lock.release()
        return True

    def _disable(self) -> None:
        with self._switch_lock:
            self._stop_epoch += 1
            self.store.update_bot_settings(enabled=False)

    def close_position(self, symbol: str) -> dict:
        b = self.broker
        self.ensure_account()
        with self._trade_lock:
            self._flatten_buys(symbol)
            order = self._exit(b, symbol)
            self._set_cooldown(symbol)  # don't let the next cycle buy it straight back
            return order

    def close_all(self, confirmed: Optional[str] = None) -> dict:
        """Pause first, then flatten everything once any in-flight order is done.
        `confirmed` is the account the user saw; nothing is closed on another one."""
        with self._switch_lock:
            self._closing_all += 1  # "paused" must still be true when this returns
        try:
            return self._close_all(confirmed)
        finally:
            with self._switch_lock:
                self._closing_all -= 1

    def _flatten_buys(self, symbol: Optional[str] = None) -> None:
        """Buys we are still following must end up sold too, however late they fill."""
        for client_id, intent in self._intents().items():
            if symbol in (None, intent["symbol"]):
                self._save_intent(client_id, {**intent, "flatten": True})

    def _close_all(self, confirmed: Optional[str]) -> dict:
        if confirmed is not None and self.account and confirmed != self.account:
            self.confirm_account(confirmed)  # refuses; don't pause an account nobody meant
        self._disable()
        b = self.broker
        if confirmed is None:
            self.ensure_account()
        else:
            self.confirm_account(confirmed)
        with self._trade_lock:
            self._flatten_buys()
            # Written down first: if we are interrupted after the stop-losses are gone,
            # the next check looks at everything that is still held.
            self._track_close(EVERYTHING)
            result = b.close_all()
            bad = {s: result["failed"][s] for s in result["unprotected"]}
            self._set_unprotected({**self.state["unprotected"], **bad})
            # What could not be closed is followed too: the next checks drop it once it is
            # sold or covered by a stop, and warn if it stays neither.
            for symbol in [*result["submitted"], *result["failed"]]:
                self._track_close(symbol)
            if not result["unconfirmed"]:
                self._untrack_close(EVERYTHING)
            for intent in self._intents().values():
                if not intent.get("accepted"):
                    result["failed"].setdefault(
                        intent["symbol"],
                        "A buy with unknown outcome may still reach Alpaca. If it does, the bot will undo it",
                    )
            result["submitted"] = [s for s in result["submitted"] if s not in result["failed"]]
            return result

    def _exit(self, b: Any, symbol: str, only: Optional[float] = None) -> dict:
        # Followed from before its stop-loss is cancelled (so also if we are interrupted)
        # until it is sold. An accepted closing order isn't a sale yet.
        self._track_close(symbol)
        try:
            order = b.exit_position(symbol, only)
        except ExitFailed as e:
            if e.unprotected:  # saved first: if we are interrupted, one of the two must exist
                self._set_unprotected({**self.state["unprotected"], symbol: str(e)})
            if not e.selling:  # otherwise some shares still depend on that sale
                self._untrack_close(symbol)
            raise
        if order.get("status") == "no_position":
            self._untrack_close(symbol)
        return order

    def _sell_late(self, b: Any, symbol: str, qty: float) -> bool:
        """Finish a close for shares that came late. False if others turned up meanwhile."""
        try:
            self._exit(b, symbol, qty)
            return True
        except OtherShares:
            return False

    def _track_close(self, symbol: str) -> None:
        self.store.set_json("closing", {**self._closing(), symbol: 0})

    def _untrack_close(self, symbol: str) -> None:
        self.store.set_json("closing", {s: n for s, n in self._closing().items() if s != symbol})

    def _closing(self) -> dict[str, int]:
        """symbol -> how many checks in a row found shares neither being sold nor covered."""
        return self.store.get_json("closing", {}) or {}

    def _check_closes(self, b: Any) -> None:
        """Warn about positions that should be closed or covered by now, but are neither."""
        with self._trade_lock:
            closing = self._closing()
            if not closing:
                return
            held = {p["symbol"] for p in b.positions()}
            if closing.pop(EVERYTHING, None) is not None:
                closing = {**dict.fromkeys(held, 0), **closing}
            safe, exposed = b.stop_protected(), b.exposed()
            for symbol, misses in list(closing.items()):
                if symbol not in held or symbol in safe:
                    del closing[symbol]
                elif symbol not in exposed:
                    closing[symbol] = 0
                elif misses == 0:
                    closing[symbol] = 1  # the position list may just be behind: look again
                else:
                    del closing[symbol]
                    message = f"{symbol}: you still hold shares that are neither being sold nor covered by a stop-loss."
                    self._set_unprotected({**self.state["unprotected"], symbol: message})
                    self.store.log("error", message, level="error", symbol=symbol)
            self.store.set_json("closing", closing)

    def _set_unprotected(self, value: dict[str, str]) -> None:
        if value != self.state["unprotected"]:
            self.store.set_json("unprotected", value)  # first: if it fails, the next try saves it
            self.state["unprotected"] = value

    def refresh_unprotected(self, b: Any) -> None:
        """Drop warnings for positions that are gone or fully covered by a stop again.
        Reads under the lock, so an older view can't erase a newer warning."""
        if not self.state["unprotected"]:
            return
        self.ensure_account()  # the warnings may belong to another one
        with self._trade_lock:
            held = {p["symbol"] for p in b.positions()}
            # Shares we know were bought count as held before the position list shows them.
            held |= {i["symbol"] for i in self._intents().values() if i.get("partial")}
            safe = b.stop_protected()
            self._set_unprotected({s: m for s, m in self.state["unprotected"].items() if s in held and s not in safe})

    def _set_cooldown(self, symbol: str, at: Optional[float] = None) -> None:
        with self._trade_lock:
            cooldowns = self.store.get_json("cooldowns", {}) or {}
            cooldowns[symbol] = at or time.time()
            self.store.set_json("cooldowns", cooldowns)

    # ----------------------------------------------------- account and intents
    def ensure_account(self) -> str:
        """The account we trade on. Asks Alpaca once: the keys can't change while running."""
        if self.account is None:
            self.verify_account(self.broker.account())
        assert self.account is not None
        return self.account

    def confirm_account(self, confirmed: Optional[str]) -> None:
        """The user confirmed an action for the account on their screen. Refuse if the
        server has been restarted with another one since."""
        current = self.ensure_account()
        if confirmed != current:
            kind = current.split(":")[0].upper()
            raise Conflict(f"This server is trading on a different account ({kind}) now. Check, then confirm again.")

    def verify_account(self, acct: dict) -> bool:
        """State such as "enabled" belongs to one Alpaca account. If the keys now point
        at another one (say, paper -> live), pause and start clean. False if changed."""
        identity = f"{'live' if self.cfg.live else 'paper'}:{acct.get('account_number')}"
        with self._trade_lock:
            known = self.store.get_json("account_identity")
            if known == identity:
                self.account = identity
                return True
            if known is not None:
                self._disable()
                left = {i["symbol"] for i in self._intents().values()} | {*self._closing(), *self.state["unprotected"]}
                # Keep the old account's state for when its keys come back: its daily
                # halt and unfinished orders are still real. One commit, so a crash can't
                # leave one account's state under the other's name.
                restored = self.store.get_json(f"state:{identity}", {}) or {}
                self.store.set_many(
                    {
                        f"state:{known}": {k: self.store.get_json(k) for k in ACCOUNT_KEYS},
                        **{k: restored.get(k) for k in ACCOUNT_KEYS},
                        "account_identity": identity,
                    }
                )
                self.state["unprotected"] = restored.get("unprotected") or {}
                self.signals = {}
                self.store.log(
                    "system",
                    f"Alpaca account changed ({known.split(':')[0]} → {identity.split(':')[0]}). "
                    "Auto-trading is paused; switch it on again when you're ready.",
                    level="warn",
                )
                if left:
                    what = ", ".join("all positions" if s == EVERYTHING else s for s in sorted(left))
                    self.store.log(
                        "error",
                        f"Unfinished on the previous account ({known.split(':')[0]}): {what}. The bot can't look after it "
                        "with the new keys. Check it in Alpaca, or put the old keys back.",
                        level="error",
                    )
            else:
                self.store.set_json("account_identity", identity)
            self.account = identity
            return known is None

    def _intents(self) -> dict[str, dict]:
        return self.store.get_json("pending_orders", {}) or {}

    def _save_intent(self, client_id: str, intent: Optional[dict]) -> None:
        intents = self._intents()
        if intent is None:
            intents.pop(client_id, None)
        else:
            intents[client_id] = intent
        self.store.set_json("pending_orders", intents)

    def _unsettled(self) -> bool:
        return bool(self._intents() or self._closing() or self.state["unprotected"])

    def unknown_buys(self) -> list[dict]:
        """Buys that Alpaca doesn't know, or with shares that are neither held nor sold."""
        return [
            {"id": client_id, "symbol": i["symbol"], "qty": i["qty"]}
            for client_id, i in self._intents().items()
            if i.get("missing") and time.time() - i["missing"] > ASK_ABOUT_BUY_SECONDS
        ]

    def release_buy(self, client_id: str) -> None:
        """The user has checked that the buy or its missing shares aren't at Alpaca.
        Shares that are there are still followed, until they are sold or covered."""
        b = self.broker
        self.ensure_account()
        with self._trade_lock:
            intent = self._intents().get(client_id)
            if intent is None or not intent.get("missing"):
                raise Conflict("The bot is following this order again. Nothing to release.")
            order = b.find_order(client_id)
            found = "Alpaca has this order or its shares after all. The bot is following it."
            if order and order["status"] not in ENDED:
                raise Conflict(found)
            position = next((p for p in b.positions() if p["symbol"] == intent["symbol"]), None)
            lost = 0.0
            if order:
                lost = self._shares_missing(intent, b.trades_since(order, intent.get("since")), position)
            if order and not lost:
                raise Conflict(found)
            kept = {**intent, "lost": intent.get("lost", 0) + lost, "missing": None} if position and order else None
            self._save_intent(client_id, kept)
            what = f"{lost:g} missing shares of a buy of" if lost else "Buy order for"
            self.store.log(
                "system", f"{what} {intent['symbol']} released: not at Alpaca", level="warn", symbol=intent["symbol"]
            )

    def settle(self) -> None:
        """Follow unfinished buys and closes to their end. Runs while paused as well."""
        try:
            b = self.broker
            self.verify_account(b.account())
            self._reconcile(b)
            self._check_closes(b)
            self.refresh_unprotected(b)
        except Exception as e:  # noqa: BLE001
            log.warning("could not settle orders: %s", e)  # tried again shortly

    def _reconcile(self, b: Any) -> list[dict]:
        """Update every unfinished buy. Returns the ones this cycle must count as taking
        up a position, because positions and orders read later may show neither."""
        reserved: list[dict] = []
        with self._trade_lock:
            for client_id, intent in self._intents().items():
                reserved.append(intent)
                try:
                    if self._settle_one(b, client_id, intent) == "unfilled":
                        reserved.pop()
                except ExitFailed as e:
                    self._flag_intent(client_id, str(e), e.unprotected)
                except Exception as e:  # noqa: BLE001
                    log.warning("order %s not settled yet: %s", client_id, e)
                    now = self._intents().get(client_id) or {}
                    if now.get("partial") and now["sl"] is not None and self._is_stuck(now):
                        self._flag_intent(client_id, self._no_stop_yet(now), True)
        return reserved

    def _flag_intent(self, client_id: str, message: str, unprotected: bool) -> None:
        intent = self._intents().get(client_id)
        if intent is None:
            return
        if unprotected:
            self._set_unprotected({**self.state["unprotected"], intent["symbol"]: message})
        if intent.get("logged") != message:  # retried often: log it once
            self.store.log("error", message, level="error", symbol=intent["symbol"])
            self._save_intent(client_id, {**intent, "logged": message})

    @staticmethod
    def _is_stuck(intent: dict) -> bool:
        return time.time() - intent["ts"] > PARTIAL_FILL_SECONDS

    @staticmethod
    def _no_stop_yet(intent: dict) -> str:
        return (
            f"{intent['symbol']}: {intent['partial']:g} shares of a partly filled buy have no stop-loss yet. "
            "The bot keeps trying."
        )

    @staticmethod
    def _shares_missing(intent: dict, trades: dict, position: Optional[dict]) -> float:
        """Shares the position must have, going by all orders since this buy, but that
        aren't in the list. Until that is 0, the list can't tell what became of the buy."""
        expected = intent.get("before", 0) + trades["net"] - intent.get("lost", 0)
        missing = expected - (position["qty"] if position else 0)
        return missing if missing > 1e-6 else 0.0

    def _settle_one(self, b: Any, client_id: str, intent: dict) -> str:
        """Returns "open", "filled" or "unfilled". The intent is dropped unless open."""
        sym = intent["symbol"]

        def note(**changes: Any) -> None:
            nonlocal intent
            if any(intent.get(k) != v for k, v in changes.items()):
                intent = {**intent, **changes}
                self._save_intent(client_id, intent)

        order = b.find_order(client_id)
        if order is None:
            # No proof that it isn't on its way: only the user can release it.
            note(missing=intent.get("missing") or time.time())
            return "open"
        if not intent.get("accepted"):
            note(accepted=True)
            self._set_cooldown(sym, intent["ts"])
            self.store.log("trade", f"BUY {sym} x{intent['qty']} confirmed by Alpaca", symbol=sym, data=order)

        def note_partial() -> float:
            """Remember a partial fill, so that a later failed lookup can't hide it."""
            filled = order["filled_qty"] or 0
            note(partial=filled if 0 < filled < intent["qty"] else None)
            return filled

        filled = note_partial()
        stuck = filled and self._is_stuck(intent)
        if order["status"] not in ENDED and (intent.get("flatten") or stuck):
            order = b.end_order(client_id) or order
            filled = note_partial()
        if order["status"] not in ENDED:
            if stuck and intent["partial"] and intent["sl"] is not None:
                raise ExitFailed(self._no_stop_yet(intent), unprotected=True)
            return "open"
        flatten, left, short = intent.get("flatten"), 0.0, 0.0
        trades: dict[str, Any] = {}
        if filled:
            position = next((p for p in b.positions() if p["symbol"] == sym), None)
            # While shares are missing from the list, do what we can with the others and
            # keep following. Only a complete list can show that ours are sold.
            trades = b.trades_since(order, intent.get("since"))
            short = self._shares_missing(intent, trades, position)
            # Of this buy's shares, how many should still be there? Alpaca doesn't say whose
            # shares a sale was of, so this only decides what to protect or sell.
            left = filled - trades["sold"]
        note(missing=(intent.get("missing") or time.time()) if short else None)
        if filled and (position is None or left <= 0):
            if short:
                return "open"
            if position and (flatten or intent["sl"] is not None):
                self._track_close(sym)  # whoever's they are, they must be covered
            self._save_intent(client_id, None)
            return "filled"
        # From here on, if something fails the intent stays and the next pass tries again.
        if filled and flatten:
            if sym not in b.unclosed():
                self._track_close(sym)  # everything that is held is being sold already
            elif position["qty"] > left or trades["others_bought"] or not self._sell_late(b, sym, position["qty"]):
                # Shares you bought yourself are or may be among them, and nobody asked us
                # to sell those. Protect as many as came late and leave the rest to the user.
                if filled < intent["qty"] and not b.protect(sym, left, intent["tp"], intent["sl"], client_id):
                    return "open"
                self._flag_intent(
                    client_id,
                    f"{sym}: {left:g} shares from a buy that arrived after you closed it were not sold, because you "
                    "may hold others as well. Sell them yourself, or give the whole position a stop-loss.",
                    True,
                )
        elif 0 < filled < intent["qty"]:
            if not b.protect(sym, left, intent["tp"], intent["sl"], client_id):
                return "open"
            if short:
                return "open"
            if intent["sl"] is not None:
                self._track_close(sym)  # warns if anything is left uncovered, like a fraction
            self.store.log(
                "trade",
                f"BUY {sym} filled {filled:g} of {intent['qty']}; the rest was cancelled",
                symbol=sym,
                data=order,
            )
        elif not filled:
            self.store.log("system", f"Buy order for {sym} ended unfilled ({order['status']})", level="warn", symbol=sym)
        if short:
            return "open"
        self._save_intent(client_id, None)
        return "filled" if filled else "unfilled"

    @staticmethod
    def _trading_day(clock: dict) -> str:
        # Alpaca's clock is in exchange time, so its date is the trading day.
        return (clock.get("timestamp") or datetime.now(timezone.utc).isoformat())[:10]

    def _is_halted(self, acct: dict, s: Any, clock: dict) -> bool:
        """Once the daily loss limit is hit, entries stay off for that trading day,
        even if equity recovers or the bot restarts."""
        day = self._trading_day(clock)
        breached = daily_loss_breached(acct["equity"], acct["last_equity"], s.max_daily_loss_pct)
        already = s.max_daily_loss_pct > 0 and self.store.get_json("halt_day") == day
        if breached and not already and clock["is_open"]:
            self.store.set_json("halt_day", day)
            self.store.log(
                "risk",
                f"Daily loss limit hit ({daily_pl_pct(acct['equity'], acct['last_equity']):.2f}%). "
                "No new entries until tomorrow.",
                level="warn",
            )
        return breached or already

    # ------------------------------------------------------------- cycle
    def cycle(self, manual: bool = False, dry_run: bool = False) -> dict:
        """One evaluation pass. `dry_run=True` never trades, whatever the switch says."""
        # Read before anything else: whatever stops trading after this line ends this
        # cycle for good, even if trading is switched on again meanwhile.
        epoch = self.stop_epoch
        if not self._cycle_lock.acquire(blocking=False):
            return {"skipped": "a cycle is already running"}
        self.state["busy"] = True
        try:
            summary = self._cycle(manual, dry_run, epoch)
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

    def _cycle(self, manual: bool, dry_run: bool, epoch: int) -> dict:
        b = self.broker
        acct = b.account()
        self.verify_account(acct)
        s = self.store.bot_settings()
        dry_run = dry_run or not s.enabled

        def still_on() -> bool:
            return epoch == self._stop_epoch and self.store.bot_settings().enabled

        summary: dict[str, Any] = {"dry_run": dry_run, "orders": [], "exits": [], "notes": []}

        clock = b.clock()
        market_open = clock["is_open"]
        self.state["market_open"] = market_open
        if not market_open and not manual:
            summary["notes"].append("Market closed")
            self.state["last_summary"] = "Market closed — waiting for open"
            return summary

        blocked = acct["trading_blocked"] or acct["account_blocked"]
        halted = self._is_halted(acct, s, clock)
        self.state["halted"] = halted
        # Settling can cancel, protect or sell. A scan only looks; the loop does the rest.
        reserved = list(self._intents().values()) if dry_run else self._reconcile(b)

        may_trade = market_open and not dry_run and not blocked
        entries_allowed = may_trade and not halted

        strat = get_strategy(s.strategy)
        params = strat.resolve(s.strategy_params.get(strat.key))
        listed = b.positions()
        before_buy = {p["symbol"]: p["qty"] or 0 for p in listed}
        positions = {p["symbol"]: p for p in listed if p["side"] == "long" and (p["qty"] or 0) > 0}
        open_orders = b.orders(status="open", limit=500)
        self._check_closes(b)
        self.refresh_unprotected(b)
        pending_buys = {o["symbol"] for o in open_orders if o["side"] == "buy"} | {i["symbol"] for i in reserved}
        bars = b.bars(s.watchlist, s.timeframe, strat.min_bars(params) + 5)

        candidates: list[str] = []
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
                    with self._trade_lock:
                        if not still_on():
                            rec["note"] = "Paused before this exit was sent"
                            continue
                        before = self._intents()
                        self._flatten_buys(sym)
                        try:
                            order = self._exit(b, sym)
                        except ExitFailed as e:
                            if not e.selling:  # nothing was sold: the next cycle decides again
                                self.store.set_json("pending_orders", before)
                            raise
                        self._set_cooldown(sym)
                    if order.get("status") == "no_position":
                        rec["note"] = "Already closed"
                        continue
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
                except Exception as e:  # noqa: BLE001
                    log.warning("latest prices failed: %s", e)
                    prices = {}
                buying_power = acct["buying_power"] - sum(
                    i["cost"] for i in reserved if not i.get("accepted")  # Alpaca counts the others itself
                )
                for sym in candidates:
                    rec = signals[sym]
                    last_trade = (self.store.get_json("cooldowns", {}) or {}).get(sym, 0)
                    cd_left = s.cooldown_minutes * 60 - (time.time() - last_trade)
                    if cd_left > 0:
                        rec["note"] = f"Cooldown ({int(cd_left // 60) + 1} min left)"
                        continue
                    if slots <= 0:
                        rec["note"] = f"Max positions ({s.max_positions}) reached"
                        continue
                    # The last bar can be hours old: never size an order or place a stop on it.
                    price = prices.get(sym)
                    if price is None or not math.isfinite(price) or price <= 0:
                        rec["note"] = "Skipped: no current price"
                        continue
                    qty = position_qty(acct["equity"], buying_power, price, s.position_size_pct)
                    if qty < 1:
                        rec["note"] = "Position size < 1 share"
                        continue
                    try:
                        tp, sl = bracket_prices(price, s.stop_loss_pct, s.take_profit_pct)
                    except ValueError as e:
                        rec["note"] = f"Skipped: {e}"
                        continue
                    with self._trade_lock:
                        if not still_on():
                            rec["note"] = "Paused before this order was sent"
                            continue
                        ts = time.time()
                        client_id = f"bot-{sym}-{int(ts)}"
                        # Written down first: if we crash or time out, the next cycle
                        # asks Alpaca about this id instead of buying again.
                        intent = {
                            "symbol": sym,
                            "qty": qty,
                            "cost": qty * price,
                            "ts": ts,
                            "before": before_buy.get(sym, 0),
                            "since": clock.get("timestamp"),  # read before the positions were
                            "tp": tp,
                            "sl": sl,
                        }
                        self._save_intent(client_id, intent)
                        try:
                            order = b.buy(sym, qty, tp, sl, client_order_id=client_id)
                        except OrderRejected as e:
                            self._save_intent(client_id, None)
                            rec["note"] = f"Order rejected: {e}"
                            self.store.log("error", f"Buy {sym} rejected: {e}", level="error", symbol=sym)
                            continue
                        except Exception as e:  # noqa: BLE001
                            # It may have gone through: keep its slot and money reserved.
                            slots -= 1
                            buying_power -= qty * price
                            self._set_cooldown(sym, ts)
                            rec["note"] = "Order status unknown — checking next cycle"
                            self.store.log("error", f"Buy {sym} unconfirmed: {e}", level="error", symbol=sym)
                            continue
                        self._set_cooldown(sym, ts)
                        # Followed until it has filled or ended.
                        self._save_intent(client_id, {**intent, "accepted": True})
                    slots -= 1
                    buying_power -= qty * price
                    rec["note"] = f"Bought {qty}"
                    summary["orders"].append(sym)
                    legs = []
                    if tp is not None:
                        legs.append(f"TP ${tp:,.2f}")
                    if sl is not None:
                        legs.append(f"SL ${sl:,.2f}")
                    self.store.log(
                        "trade",
                        f"BUY {sym} x{qty} @ ~${price:,.2f}" + (f" ({', '.join(legs)})" if legs else "") + f" — {signals[sym]['reason']}",
                        symbol=sym,
                        data=order,
                    )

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

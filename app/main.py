"""FastAPI app: JSON API + the mobile web UI + the background trading loop."""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ValidationError

from .auth import COOKIE, Auth
from .broker import TIMEFRAMES, ExitFailed
from .config import get_settings
from .engine import Conflict, Engine
from .store import BotSettings, Store
from .strategies import STRATEGIES

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")

cfg = get_settings()
store = Store(Path(cfg.data_dir) / "bot.db")
engine = Engine(store, cfg)
auth = Auth(cfg.app_password, cfg.resolved_secret_key(), cfg.session_days, cfg.cookie_secure)

STATIC = Path(__file__).parent / "static"
mimetypes.add_type("application/manifest+json", ".webmanifest")


@asynccontextmanager
async def lifespan(_: FastAPI):
    if not auth.configured:
        log.warning("APP_PASSWORD is not set — the web UI will refuse all logins.")
    err = engine.broker_error()
    if err:
        log.warning("Broker not ready: %s", err)
    else:
        log.info("Connected to Alpaca (%s trading)", "LIVE" if cfg.live else "paper")
    store.log("system", f"Bot started ({'LIVE' if cfg.live else 'paper'} mode)")
    if not err:
        try:  # best effort: every cycle checks again before it trades
            await asyncio.to_thread(engine.ensure_account)
        except Exception as e:  # noqa: BLE001
            log.warning("Could not check the Alpaca account: %s", e)
    await engine.start()
    yield
    await engine.stop()


app = FastAPI(title="Cindertick", lifespan=lifespan, docs_url=None, redoc_url=None)


# ------------------------------------------------------------------ helpers
def require_auth(request: Request) -> None:
    auth.require(request)
    # Light CSRF guard on top of SameSite=Strict: mutations must come from our JS.
    if request.method in ("POST", "PUT", "DELETE") and request.headers.get("x-requested-with") != "fetch":
        raise HTTPException(status_code=403, detail="Missing X-Requested-With header")


def broker():
    try:
        return engine.broker
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=str(e))


@app.exception_handler(Conflict)
async def conflict(_: Request, exc: Conflict):
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    # Alpaca API errors (bad symbol, insufficient buying power, ...) end up here.
    log.exception("Unhandled error on %s", request.url.path)
    return JSONResponse(status_code=502, content={"detail": f"{type(exc).__name__}: {exc}"})


Authed = Depends(require_auth)


# --------------------------------------------------------------------- auth
class LoginBody(BaseModel):
    password: str


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/session")
def session(request: Request):
    return {"authenticated": auth.valid(request.cookies.get(COOKIE)), "configured": auth.configured}


@app.post("/api/login")
def login(body: LoginBody, request: Request, response: Response):
    if not auth.configured:
        raise HTTPException(status_code=503, detail="APP_PASSWORD is not set on the server")
    if not auth.check_password(body.password, request.client.host if request.client else "unknown"):
        time.sleep(1)
        raise HTTPException(status_code=401, detail="Wrong password")
    response.set_cookie(
        COOKIE,
        auth.issue(),
        max_age=auth.max_age,
        httponly=True,
        secure=auth.secure,
        samesite="strict",
    )
    return {"ok": True}


@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE)
    return {"ok": True}


# ------------------------------------------------------------------- status
@app.get("/api/status", dependencies=[Authed])
def status():
    s = store.bot_settings()
    err = engine.broker_error()
    clock = None
    if not err:
        try:
            clock = engine.broker.clock()
            engine.ensure_account()
        except Exception as e:  # noqa: BLE001
            err = str(e)
    return {
        "mode": "live" if cfg.live else "paper",
        # Sent back with every trading action, so it can't hit an account the user didn't see.
        "account": engine.account,
        "unknown_buys": engine.unknown_buys(),
        "broker_error": err,
        "enabled": s.enabled,
        "strategy": STRATEGIES[s.strategy].name,
        "timeframe": s.timeframe,
        "interval_minutes": s.interval_minutes,
        "clock": clock,
        "engine": engine.state,
        "server_time": time.time(),
    }


@app.get("/api/account", dependencies=[Authed])
def account():
    return broker().account()


@app.get("/api/positions", dependencies=[Authed])
def positions():
    b = broker()
    out = b.positions()
    if engine.state["unprotected"]:
        engine.refresh_unprotected(b)
    return out


@app.get("/api/orders", dependencies=[Authed])
def orders(status: str = "all", limit: int = 50):
    if status not in ("all", "open", "closed"):
        raise HTTPException(400, "status must be all, open or closed")
    return broker().orders(status=status, limit=max(1, min(limit, 500)))


HISTORY = {"1D": ("1D", "5Min"), "1W": ("1W", "1H"), "1M": ("1M", "1D"), "3M": ("3M", "1D"), "1A": ("1A", "1D")}


@app.get("/api/history", dependencies=[Authed])
def history(period: str = "1M"):
    if period not in HISTORY:
        raise HTTPException(400, f"period must be one of {list(HISTORY)}")
    p, tf = HISTORY[period]
    return broker().portfolio_history(p, tf)


@app.get("/api/signals", dependencies=[Authed])
def signals():
    s = store.bot_settings()
    return {"signals": [engine.signals[x] for x in s.watchlist if x in engine.signals], "last_run": engine.state["last_run"]}


@app.get("/api/events", dependencies=[Authed])
def events(limit: int = 100, kinds: Optional[str] = None):
    return store.events(limit=limit, kinds=[k for k in (kinds or "").split(",") if k] or None)


# ----------------------------------------------------------------- settings
@app.get("/api/settings", dependencies=[Authed])
def get_bot_settings():
    return {
        "settings": store.bot_settings().model_dump(),
        "strategies": [s.describe() for s in STRATEGIES.values()],
        "timeframes": list(TIMEFRAMES),
    }


@app.put("/api/settings", dependencies=[Authed])
def put_bot_settings(body: dict[str, Any]):
    changes = {k: v for k, v in body.items() if k in BotSettings.model_fields and k != "enabled"}
    try:
        new = store.update_bot_settings(**changes)
    except ValidationError as e:
        raise HTTPException(422, "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()))
    store.log("settings", "Settings updated")
    engine.poke()
    return {"settings": new.model_dump()}


class AccountBody(BaseModel):
    account: Optional[str] = None  # `account` from /api/status, as the user saw it


class EnableBody(AccountBody):
    enabled: bool


@app.post("/api/bot/enable", dependencies=[Authed])
def enable_bot(body: EnableBody):
    epoch = engine.stop_epoch  # before the slow part: a stop that comes later must win
    if body.enabled:
        err = engine.broker_error()
        if err:
            raise HTTPException(503, err)
        engine.confirm_account(body.account)
    drained = engine.set_enabled(body.enabled, epoch)
    store.log("system", "Auto-trading ENABLED" if body.enabled else "Auto-trading paused", level="warn" if body.enabled else "info")
    if not drained:
        store.log("system", "Paused, but one order was still being sent. Check your orders.", level="warn")
    engine.poke()
    return {"enabled": store.bot_settings().enabled, "in_flight": not drained}


class RunBody(AccountBody):
    dry_run: bool = True  # trading has to be asked for


@app.post("/api/bot/run", dependencies=[Authed])
async def run_now(body: RunBody):
    broker()
    if not body.dry_run:
        await asyncio.to_thread(engine.confirm_account, body.account)
    return await engine.run_cycle(manual=True, dry_run=body.dry_run)


# ------------------------------------------------------------------ actions
@app.post("/api/positions/{symbol}/close", dependencies=[Authed])
def close_position(symbol: str, body: AccountBody):
    symbol = symbol.upper()
    broker()
    engine.confirm_account(body.account)
    try:
        order = engine.close_position(symbol)
    except ExitFailed as e:
        store.log("error", str(e), level="error", symbol=symbol)
        raise HTTPException(502, str(e))
    store.log("trade", f"Manual close {symbol}", symbol=symbol, data=order)
    return order


@app.post("/api/positions/close-all", dependencies=[Authed])
def close_all(body: AccountBody):
    """Panic button: pause the bot, cancel all orders, flatten everything."""
    try:
        result = engine.close_all(body.account or "")
    except Conflict:
        raise
    except Exception as e:  # noqa: BLE001
        msg = f"CLOSE ALL could not be confirmed: {e}. Auto-trading is paused; check your positions in Alpaca."
        store.log("error", msg, level="error")
        raise HTTPException(502, msg)
    finally:
        engine.poke()
    n = len(result["submitted"])
    store.log(
        "trade",
        f"Manual CLOSE ALL — {n} closing order{'s' * (n != 1)} sent, auto-trading paused",
        level="warn",
        data=result,
    )
    for symbol, why in result["failed"].items():
        store.log("error", f"CLOSE ALL: {symbol} — {why}", level="error", symbol=symbol)
    if result["unconfirmed"]:
        store.log(
            "error",
            f"CLOSE ALL: could not confirm the result ({result['unconfirmed']}). Check your positions in Alpaca.",
            level="error",
        )
    return result


@app.post("/api/orders/unknown/{client_id}/release", dependencies=[Authed])
def release_buy(client_id: str, body: AccountBody):
    broker()
    engine.confirm_account(body.account)
    engine.release_buy(client_id)
    return {"ok": True}


@app.delete("/api/orders/{order_id}", dependencies=[Authed])
def cancel_order(order_id: str):
    broker().cancel_order(order_id)
    store.log("trade", f"Cancelled order {order_id[:8]}")
    return {"ok": True}


# ---------------------------------------------------------------------- UI
@app.middleware("http")
async def no_cache_api(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    else:
        response.headers.setdefault("Cache-Control", "no-cache")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    return response


app.mount("/", StaticFiles(directory=STATIC, html=True), name="ui")

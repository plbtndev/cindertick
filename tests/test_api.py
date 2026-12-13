"""API smoke tests: auth gate, settings round-trip, static UI."""

import importlib
import os

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("APP_PASSWORD", "hunter2")
    monkeypatch.setenv("ALPACA_API_KEY", "")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "")
    from app import config

    config.get_settings.cache_clear()
    import app.main as main

    importlib.reload(main)
    with TestClient(main.app) as c:
        yield c


H = {"X-Requested-With": "fetch"}


def login(c):
    r = c.post("/api/login", json={"password": "hunter2"})
    assert r.status_code == 200


def test_ui_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "Cindertick" in r.text
    assert client.get("/app.js").status_code == 200


def test_auth_required(client):
    assert client.get("/api/status").status_code == 401
    assert client.post("/api/login", json={"password": "nope"}).status_code == 401
    login(client)
    r = client.get("/api/status")
    assert r.status_code == 200
    body = r.json()
    assert body["mode"] == "paper"
    assert "ALPACA_API_KEY" in body["broker_error"]


def test_mutation_needs_header(client):
    login(client)
    assert client.put("/api/settings", json={"max_positions": 3}).status_code == 403


def test_settings_roundtrip(client):
    login(client)
    r = client.put("/api/settings", json={"watchlist": ["tsla", " amd ", "TSLA", "bad symbol!"], "max_positions": 3}, headers=H)
    assert r.status_code == 200, r.text
    s = client.get("/api/settings").json()["settings"]
    assert s["watchlist"] == ["TSLA", "AMD"] and s["max_positions"] == 3
    assert client.put("/api/settings", json={"timeframe": "7Min"}, headers=H).status_code == 422
    # enabled can't be flipped through the settings endpoint
    client.put("/api/settings", json={"enabled": True}, headers=H)
    assert client.get("/api/settings").json()["settings"]["enabled"] is False


def test_enable_refused_without_broker(client):
    login(client)
    r = client.post("/api/bot/enable", json={"enabled": True, "mode": "paper"}, headers=H)
    assert r.status_code == 503


# ---------------------------------------------------------- trading endpoints
class StubBroker:
    def __init__(self):
        self.exit_error = None

    def account(self):
        return {"account_number": "PA1", "equity": 1.0, "last_equity": 1.0}

    def exit_position(self, symbol):
        if self.exit_error:
            raise self.exit_error
        return {"id": "x", "symbol": symbol}

    def close_all(self):
        return {"submitted": ["BBB"], "failed": {"AAA": "halted"}, "unprotected": ["AAA"], "unconfirmed": "timed out"}


@pytest.fixture
def trading(client):
    import app.main as main

    stub = StubBroker()
    main.engine._factory = lambda cfg: stub
    login(client)
    return client, main, stub


def test_run_is_a_dry_run_unless_asked(trading):
    client, main, _ = trading
    seen = []
    main.engine.cycle = lambda manual, dry_run: seen.append((manual, dry_run)) or {}
    client.post("/api/bot/run", json={}, headers=H)
    client.post("/api/bot/run", json={"dry_run": False, "mode": "paper"}, headers=H)
    for mode in ({}, {"mode": "live"}):  # not confirmed for this account
        assert client.post("/api/bot/run", json={"dry_run": False, **mode}, headers=H).status_code == 409
    assert seen == [(True, True), (True, False)]


def test_close_all_pauses_and_reports_failures(trading):
    client, main, _ = trading
    assert client.post("/api/bot/enable", json={"enabled": True, "mode": "paper"}, headers=H).json()["enabled"]
    r = client.post("/api/positions/close-all", headers=H)
    assert r.json()["failed"] == {"AAA": "halted"}
    assert main.store.bot_settings().enabled is False
    assert main.engine.state["unprotected"] == {"AAA": "halted"}
    errors = " ".join(e["message"] for e in main.store.events(kinds=["error"]))
    assert "AAA" in errors and "timed out" in errors


def test_close_all_pauses_even_if_alpaca_is_down(trading):
    client, main, stub = trading
    client.post("/api/bot/enable", json={"enabled": True, "mode": "paper"}, headers=H)
    stub.close_all = lambda: (_ for _ in ()).throw(RuntimeError("down"))
    r = client.post("/api/positions/close-all", headers=H)
    assert r.status_code == 502 and "could not be confirmed" in r.json()["detail"]
    assert main.store.bot_settings().enabled is False


def test_failed_close_is_reported(trading):
    from app.broker import ExitFailed

    client, _, stub = trading
    stub.exit_error = ExitFailed("AAA has no stop", unprotected=True)
    r = client.post("/api/positions/aaa/close", headers=H)
    assert r.status_code == 502 and r.json()["detail"] == "AAA has no stop"


def test_saving_settings_cannot_undo_a_pause(tmp_path):
    import threading

    from app.store import Store

    store = Store(tmp_path / "s.db")
    for _ in range(30):
        store.update_bot_settings(enabled=True)
        threads = [
            threading.Thread(target=store.update_bot_settings, kwargs={"max_positions": 7}),
            threading.Thread(target=store.update_bot_settings, kwargs={"enabled": False}),
        ]
        [t.start() for t in threads]
        [t.join() for t in threads]
        s = store.bot_settings()
        assert s.enabled is False and s.max_positions == 7


def test_login_limit_is_per_address():
    from fastapi import HTTPException

    from app import auth as auth_mod

    a = auth_mod.Auth("pw", "secret", 1, True)
    for _ in range(auth_mod.MAX_FAILURES):
        assert a.check_password("bad", "100.64.0.1") is False
    with pytest.raises(HTTPException) as e:
        a.check_password("pw", "100.64.0.1")  # even the right password has to wait
    assert e.value.status_code == 429
    assert a.check_password("pw", "100.64.0.2") is True
    for i in range(auth_mod.MAX_SOURCES + 50):
        a.check_password("bad", f"s{i}")
    assert len(a._failures) == auth_mod.MAX_SOURCES


@pytest.mark.parametrize("mode", [None, "paper"])
def test_paper_confirmation_cannot_enable_a_live_account(trading, monkeypatch, mode):
    client, main, _ = trading
    monkeypatch.setattr(type(main.cfg), "live", property(lambda self: True))
    r = client.post("/api/bot/enable", json={"enabled": True, "mode": mode}, headers=H)
    assert r.status_code == 409 and "LIVE" in r.json()["detail"]
    assert main.store.bot_settings().enabled is False
    assert client.post("/api/bot/enable", json={"enabled": True, "mode": "live"}, headers=H).status_code == 200


def test_pause_says_when_an_order_is_still_being_sent(trading):
    client, main, _ = trading
    client.post("/api/bot/enable", json={"enabled": True, "mode": "paper"}, headers=H)
    main.engine.drain_seconds = 0.05
    with main.engine._trade_lock:  # held by this thread, requests run in another
        r = client.post("/api/bot/enable", json={"enabled": False}, headers=H)
    assert r.json() == {"enabled": False, "in_flight": True}
    assert client.post("/api/bot/enable", json={"enabled": False}, headers=H).json()["in_flight"] is False

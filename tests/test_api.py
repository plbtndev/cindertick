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
    r = client.post("/api/bot/enable", json={"enabled": True}, headers=H)
    assert r.status_code == 503

"""SQLite persistence: bot settings (editable from the UI) and an activity log."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator

from .broker import TIMEFRAMES
from .strategies import STRATEGIES


class BotSettings(BaseModel):
    enabled: bool = False  # auto-trading switch
    watchlist: list[str] = Field(default_factory=lambda: ["SPY", "QQQ", "AAPL", "MSFT", "NVDA"])
    strategy: str = "sma_crossover"
    strategy_params: dict[str, dict[str, float]] = Field(default_factory=dict)
    timeframe: str = "1Hour"
    interval_minutes: int = Field(5, ge=1, le=240)
    position_size_pct: float = Field(5.0, gt=0, le=100)
    max_positions: int = Field(5, ge=1, le=50)
    stop_loss_pct: float = Field(2.0, ge=0, le=50)
    take_profit_pct: float = Field(4.0, ge=0, le=200)
    max_daily_loss_pct: float = Field(3.0, ge=0, le=100)
    cooldown_minutes: int = Field(60, ge=0, le=10080)

    @field_validator("watchlist")
    @classmethod
    def _clean_watchlist(cls, v: list[str]) -> list[str]:
        seen: list[str] = []
        for s in v:
            s = s.strip().upper()
            if s and s.replace(".", "").isalnum() and len(s) <= 10 and s not in seen:
                seen.append(s)
        if len(seen) > 50:
            raise ValueError("watchlist is limited to 50 symbols")
        return seen

    @field_validator("strategy")
    @classmethod
    def _check_strategy(cls, v: str) -> str:
        if v not in STRATEGIES:
            raise ValueError(f"unknown strategy {v}")
        return v

    @field_validator("timeframe")
    @classmethod
    def _check_tf(cls, v: str) -> str:
        if v not in TIMEFRAMES:
            raise ValueError(f"timeframe must be one of {list(TIMEFRAMES)}")
        return v


class Store:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    level TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    symbol TEXT,
                    message TEXT NOT NULL,
                    data TEXT
                );
                CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
                """
            )
            self._db.commit()

    # -------------------------------------------------------------- settings
    def bot_settings(self) -> BotSettings:
        raw = self._get("bot_settings")
        if raw:
            try:
                return BotSettings.model_validate_json(raw)
            except Exception:
                pass
        return BotSettings()

    def save_bot_settings(self, s: BotSettings) -> None:
        self._set("bot_settings", s.model_dump_json())

    def update_bot_settings(self, **changes: Any) -> BotSettings:
        """Change some settings and keep the rest. The read and the write happen under
        one lock, so saving settings can't undo a pause that lands in between."""
        with self._lock:
            new = BotSettings.model_validate({**self.bot_settings().model_dump(), **changes})
            self.save_bot_settings(new)
            return new

    def get_json(self, key: str, default: Any = None) -> Any:
        raw = self._get(key)
        return json.loads(raw) if raw else default

    def set_json(self, key: str, value: Any) -> None:
        self._set(key, json.dumps(value))

    def _get(self, key: str) -> Optional[str]:
        with self._lock:
            row = self._db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_many(self, values: dict[str, Any]) -> None:
        """Write several JSON values in one commit: after a crash, all are there or none."""
        self._write([(k, json.dumps(v)) for k, v in values.items()])

    def _set(self, key: str, value: str) -> None:
        self._write([(key, value)])

    def _write(self, rows: list[tuple[str, str]]) -> None:
        with self._lock, self._db:  # the connection commits, or rolls back on an error
            self._db.executemany(
                "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", rows
            )

    # ---------------------------------------------------------------- events
    def log(self, kind: str, message: str, level: str = "info", symbol: str | None = None, data: Any = None) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO events(ts, level, kind, symbol, message, data) VALUES(?,?,?,?,?,?)",
                (time.time(), level, kind, symbol, message, json.dumps(data) if data is not None else None),
            )
            # keep the log bounded
            self._db.execute("DELETE FROM events WHERE id <= (SELECT MAX(id) FROM events) - 5000")
            self._db.commit()

    def events(self, limit: int = 100, kinds: list[str] | None = None) -> list[dict]:
        q = "SELECT * FROM events"
        args: list[Any] = []
        if kinds:
            q += f" WHERE kind IN ({','.join('?' * len(kinds))})"
            args.extend(kinds)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, min(limit, 1000)))
        with self._lock:
            rows = self._db.execute(q, args).fetchall()
        return [
            {**dict(r), "data": json.loads(r["data"]) if r["data"] else None}
            for r in rows
        ]

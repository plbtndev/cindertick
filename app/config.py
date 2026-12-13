"""Environment configuration. Secrets live here (env / .env), never in the UI."""

from __future__ import annotations

import os
import secrets
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Alpaca credentials
    alpaca_api_key: str = ""
    alpaca_secret_key: str = ""
    # Paper trading is the default. Going live needs BOTH alpaca_paper=false
    # and allow_live_trading=true.
    alpaca_paper: bool = True
    allow_live_trading: bool = False
    # "iex" is free; use "sip" only with a paid market-data subscription.
    alpaca_data_feed: str = "iex"

    # Web UI
    app_password: str = ""
    secret_key: str = ""
    cookie_secure: bool = False  # set true when served over HTTPS (Tailscale serve)
    session_days: int = 30

    data_dir: str = "./data"

    @property
    def live(self) -> bool:
        return (not self.alpaca_paper) and self.allow_live_trading

    @property
    def live_misconfigured(self) -> bool:
        """ALPACA_PAPER=false without the second confirmation flag."""
        return (not self.alpaca_paper) and not self.allow_live_trading

    @property
    def has_credentials(self) -> bool:
        return bool(self.alpaca_api_key and self.alpaca_secret_key)

    def resolved_secret_key(self) -> str:
        """Use SECRET_KEY if given, otherwise a random key persisted in data_dir."""
        if self.secret_key:
            return self.secret_key
        path = Path(self.data_dir) / "secret.key"
        if path.exists():
            return path.read_text().strip()
        path.parent.mkdir(parents=True, exist_ok=True)
        key = secrets.token_urlsafe(48)
        path.write_text(key)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return key


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    Path(s.data_dir).mkdir(parents=True, exist_ok=True)
    return s

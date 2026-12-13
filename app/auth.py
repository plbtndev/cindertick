"""Single-user password login with an HMAC-signed session cookie."""

from __future__ import annotations

import hashlib
import hmac
import threading
import time
from collections import deque

from fastapi import HTTPException, Request

COOKIE = "cindertick_session"
MAX_FAILURES = 10
FAILURE_WINDOW = 300  # seconds
MAX_SOURCES = 1000  # addresses remembered at once


class Auth:
    def __init__(self, password: str, secret: str, days: int, secure: bool):
        self.password = password
        self.secret = secret.encode()
        self.max_age = days * 86400
        self.secure = secure
        # Per client address, so one device guessing can't lock out the owner's.
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        # Changing APP_PASSWORD invalidates existing sessions.
        self._pw_tag = hashlib.sha256(password.encode()).hexdigest()[:16]

    @property
    def configured(self) -> bool:
        return bool(self.password)

    def _sig(self, expires: int) -> str:
        msg = f"session:{expires}:{self._pw_tag}".encode()
        return hmac.new(self.secret, msg, hashlib.sha256).hexdigest()

    def issue(self) -> str:
        expires = int(time.time()) + self.max_age
        return f"{expires}.{self._sig(expires)}"

    def valid(self, token: str | None) -> bool:
        if not token or not self.configured or "." not in token:
            return False
        exp_s, sig = token.split(".", 1)
        try:
            expires = int(exp_s)
        except ValueError:
            return False
        return expires > time.time() and hmac.compare_digest(sig, self._sig(expires))

    def check_password(self, attempt: str, source: str) -> bool:
        """Raises 429 once `source` has failed too often. Checking and counting happen
        under one lock so parallel guesses can't slip past the limit."""
        with self._lock:
            now = time.time()
            failures = self._failures.pop(source, deque())
            while failures and failures[0] < now - FAILURE_WINDOW:
                failures.popleft()
            locked = len(failures) >= MAX_FAILURES
            ok = not locked and self.configured and hmac.compare_digest(attempt.encode(), self.password.encode())
            if not ok:
                if not locked:
                    failures.append(now)
                self._failures[source] = failures  # re-inserted last = most recent
                while len(self._failures) > MAX_SOURCES:
                    self._failures.pop(next(iter(self._failures)))
        if locked:
            raise HTTPException(status_code=429, detail="Too many attempts — try again in a few minutes")
        return ok

    def require(self, request: Request) -> None:
        if not self.valid(request.cookies.get(COOKIE)):
            raise HTTPException(status_code=401, detail="Not logged in")

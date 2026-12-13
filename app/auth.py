"""Single-user password login with an HMAC-signed session cookie."""

from __future__ import annotations

import hashlib
import hmac
import time
from collections import deque

from fastapi import HTTPException, Request

COOKIE = "cindertick_session"


class Auth:
    def __init__(self, password: str, secret: str, days: int, secure: bool):
        self.password = password
        self.secret = secret.encode()
        self.max_age = days * 86400
        self.secure = secure
        self._failures: deque[float] = deque()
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

    def locked_out(self) -> bool:
        now = time.time()
        while self._failures and self._failures[0] < now - 300:
            self._failures.popleft()
        return len(self._failures) >= 10

    def check_password(self, attempt: str) -> bool:
        ok = self.configured and hmac.compare_digest(attempt.encode(), self.password.encode())
        if not ok:
            self._failures.append(time.time())
        return ok

    def require(self, request: Request) -> None:
        if not self.valid(request.cookies.get(COOKIE)):
            raise HTTPException(status_code=401, detail="Not logged in")

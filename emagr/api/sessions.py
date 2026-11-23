"""Server-side human sessions.

The browser receives an HttpOnly session cookie plus a readable CSRF cookie.
Neither alone is authority: the pair must match a session created by this
server and not be expired. Agent and admin credentials never use this path.
"""
from __future__ import annotations

import hmac
import secrets
import threading
import time
from dataclasses import dataclass


@dataclass
class Session:
    csrf: str
    expires_at: float


class SessionStore:
    def __init__(self, ttl_seconds: int = 3600):
        self.ttl = ttl_seconds
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    def create(self) -> tuple[str, str]:
        session_id = secrets.token_urlsafe(24)
        csrf = secrets.token_urlsafe(24)
        with self._lock:
            self._sessions[session_id] = Session(csrf, time.time() + self.ttl)
        return session_id, csrf

    def verify(self, session_id: str, csrf: str) -> bool:
        if not session_id or not csrf:
            return False
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return False
            if session.expires_at <= time.time():
                self._sessions.pop(session_id, None)
                return False
            session = Session(session.csrf, session.expires_at)
        return hmac.compare_digest(session.csrf, csrf)

    def revoke(self, session_id: str) -> None:
        with self._lock:
            self._sessions.pop(session_id, None)

    def purge(self) -> int:
        now = time.time()
        with self._lock:
            stale = [key for key, value in self._sessions.items() if value.expires_at <= now]
            for key in stale:
                self._sessions.pop(key, None)
        return len(stale)

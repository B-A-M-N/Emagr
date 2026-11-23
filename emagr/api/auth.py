"""HTTP authentication and authorization.

Human authority comes only from a server-created session. CSRF tokens are bound
to that session and are never an authentication mechanism by themselves.
Agent identity comes from the authenticated bearer credential, never a header.
"""
from __future__ import annotations

import hmac
from dataclasses import dataclass

from ..core.errors import AuthenticationError, AuthorizationError, InvalidRequest, UnsupportedMediaType

MUTATIONS = {"POST", "PUT", "PATCH", "DELETE"}
PUBLIC_GETS = {"/", "/healthz", "/readyz", "/v1/config", "/v1/providers", "/v1/session"}
PAIRING_PATHS = {"/v1/session"}


@dataclass(frozen=True)
class Principal:
    role: str          # human | agent | admin | public
    identity: str = ""

    def allows(self, *roles: str) -> bool:
        return self.role in roles or self.role == "admin"


def parse_cookies(header: str) -> dict[str, str]:
    result = {}
    for part in (header or "").split(";"):
        name, sep, value = part.strip().partition("=")
        if sep:
            result[name] = value
    return result


def check_host(headers, cfg) -> None:
    raw = (headers.get("Host") or "").strip().lower()
    if not raw:
        raise AuthenticationError("missing Host header")
    bare = raw[1:-1] if raw.startswith("[") and "]" in raw else raw.rsplit(":", 1)[0]
    if raw not in cfg.allowed_hosts and bare not in cfg.allowed_hosts:
        raise AuthenticationError("unexpected Host header")


def _public_get(path: str) -> bool:
    return path in PUBLIC_GETS or path.startswith(("/web/", "/assets/"))


def authenticate(method: str, headers, cfg, path: str = "") -> Principal:
    """Authenticate humans by server-issued session, agents by scoped bearer token."""
    check_host(headers, cfg)
    if method in MUTATIONS:
        media = (headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if media != "application/json":
            raise UnsupportedMediaType("JSON mutation endpoints require Content-Type: application/json")
        origin = headers.get("Origin")
        if origin:
            normalized = origin.strip().lower().rstrip("/")
            host = (headers.get("Host") or "").strip().lower()
            same_origin = normalized in (f"http://{host}", f"https://{host}")
            if normalized not in cfg.allowed_origins and not same_origin:
                raise AuthorizationError("untrusted Origin rejected")

    if method == "POST" and path in PAIRING_PATHS:
        return Principal("public")

    authorization = headers.get("Authorization", "")
    if authorization.startswith("Bearer "):
        return _bearer(authorization[7:], cfg)

    if method == "GET" and _public_get(path):
        return Principal("public")

    cookies = parse_cookies(headers.get("Cookie", ""))
    session_id = cookies.get("emagr_session", "")
    csrf_cookie = cookies.get("emagr_csrf", "")
    if not cfg.sessions.verify(session_id, csrf_cookie):
        raise AuthenticationError("authenticated human session required")
    if method in MUTATIONS:
        supplied = headers.get("X-CSRF-Token", "")
        if not supplied or not hmac.compare_digest(csrf_cookie, supplied):
            raise AuthenticationError("missing or invalid CSRF token")
    return Principal("human", session_id)


def _bearer(token: str, cfg) -> Principal:
    for candidate, identity in getattr(cfg, "agent_tokens", {}).items():
        if candidate and identity and hmac.compare_digest(token, candidate):
            return Principal("agent", identity)
    if cfg.agent_token and hmac.compare_digest(token, cfg.agent_token):
        return Principal("agent", cfg.agent_id)
    if cfg.admin_token and hmac.compare_digest(token, cfg.admin_token):
        return Principal("admin", "admin-token")
    raise AuthenticationError("invalid credentials")

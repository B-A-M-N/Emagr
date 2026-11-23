"""Validated runtime configuration. Secrets are never exposed in API metadata."""
from __future__ import annotations

import json
import os
import secrets
import stat
from dataclasses import dataclass, field
from pathlib import Path

from .api.sessions import SessionStore


def _int(name: str, default: int, low: int, high: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return value


def _csv(name: str, default: str) -> frozenset[str]:
    return frozenset(x.strip() for x in os.environ.get(name, default).split(",") if x.strip())


@dataclass(frozen=True)
class Config:
    data_dir: Path
    web_path: Path
    host: str = "127.0.0.1"
    port: int = 8769
    allowed_hosts: frozenset[str] = field(default_factory=lambda: frozenset({
        "127.0.0.1", "localhost", "[::1]", "127.0.0.1:8769", "localhost:8769"}))
    allowed_origins: frozenset[str] = frozenset()
    agent_token: str = ""
    admin_token: str = ""
    agent_tokens: dict[str, str] = field(default_factory=dict, repr=False)
    agent_id: str = "agent-token"
    owner_token: str = ""
    trust_localhost: bool = False
    sessions: SessionStore = field(default_factory=SessionStore, repr=False, compare=False)
    max_request_bytes: int = 48 * 1024 * 1024
    max_image_bytes: int = 15 * 1024 * 1024
    max_image_pixels: int = 40_000_000
    max_image_dimension: int = 8192
    max_annotations: int = 20
    event_history_limit: int = 2000
    sse_queue_size: int = 64
    sse_heartbeat_seconds: float = 15.0
    max_attempts: int = 3
    lease_seconds: int = 600
    provider: str = "cloudflare"
    adapter_url: str = ""
    adapter_token: str = ""
    provider_timeout_seconds: int = 180
    credentials_file: Path | None = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "emagr.sqlite3"

    @property
    def blob_dir(self) -> Path:
        return self.data_dir / "blobs"

    @classmethod
    def from_env(cls, root: Path | None = None) -> "Config":
        package_dir = Path(__file__).resolve().parent
        project_root = package_dir.parent
        root = root or project_root
        data_dir = Path(os.environ.get("EMAGR_DATA_DIR", str(root / "data"))).resolve()
        data_dir.mkdir(parents=True, exist_ok=True)
        allowed_hosts = _csv("EMAGR_ALLOWED_HOSTS",
                             "127.0.0.1,localhost,[::1],127.0.0.1:8769,localhost:8769")
        # Allowed origins default to the loopback origins of the configured port.
        port = _int("EMAGR_PORT", 8769, 1, 65535)
        allowed_origins = _csv(
            "EMAGR_ALLOWED_ORIGINS",
            f"http://127.0.0.1:{port},http://localhost:{port},http://[::1]:{port}")
        tokens = _load_or_create_tokens(data_dir)
        agent_tokens, shared_agent_token = _load_agent_tokens(tokens.get("agent_token", ""))
        effective_admin_token = os.environ.get("EMAGR_ADMIN_TOKEN", tokens.get("admin_token", ""))
        owner_token = _load_owner_token(effective_admin_token)
        trust_localhost = os.environ.get("EMAGR_TRUST_LOCALHOST", "").strip().lower() \
            in ("1", "true", "yes", "on")
        host = os.environ.get("EMAGR_HOST", "127.0.0.1")
        if trust_localhost and host.strip("[]") not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("EMAGR_TRUST_LOCALHOST=1 requires a loopback EMAGR_HOST")
        provider = os.environ.get("EMAGR_PROVIDER", os.environ.get("IMAGE_PROVIDER", "cloudflare")).lower()
        if provider not in {"cloudflare", "http", "mock"}:
            raise ValueError(f"unsupported EMAGR_PROVIDER: {provider}")
        return cls(
            data_dir=data_dir,
            web_path=Path(os.environ.get("EMAGR_WEB_PATH", str(package_dir / "web" / "index.html"))),
            host=host,
            port=port,
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
            agent_token=shared_agent_token,
            admin_token=effective_admin_token,
            agent_tokens=agent_tokens,
            agent_id=os.environ.get("EMAGR_AGENT_ID", "agent-token"),
            owner_token=owner_token,
            trust_localhost=trust_localhost,
            max_request_bytes=_int("EMAGR_MAX_REQUEST_BYTES", 48 * 1024 * 1024, 1024, 512 * 1024 * 1024),
            max_image_bytes=_int("EMAGR_MAX_IMAGE_BYTES", 15 * 1024 * 1024, 1024, 256 * 1024 * 1024),
            max_image_pixels=_int("EMAGR_MAX_IMAGE_PIXELS", 40_000_000, 100, 500_000_000),
            max_image_dimension=_int("EMAGR_MAX_IMAGE_DIMENSION", 8192, 64, 65536),
            max_annotations=_int("EMAGR_MAX_ANNOTATIONS", 20, 1, 100),
            event_history_limit=_int("EMAGR_EVENT_HISTORY_LIMIT", 2000, 10, 1_000_000),
            sse_queue_size=_int("EMAGR_SSE_QUEUE_SIZE", 64, 1, 10000),
            provider_timeout_seconds=_int("EMAGR_PROVIDER_TIMEOUT", 180, 1, 900),
            max_attempts=_int("EMAGR_MAX_ATTEMPTS", 3, 1, 20),
            lease_seconds=_int("EMAGR_LEASE_SECONDS", 600, 10, 86400),
            provider=provider,
            adapter_url=os.environ.get("IMAGE_ADAPTER_URL", ""),
            adapter_token=os.environ.get("IMAGE_ADAPTER_TOKEN", ""),
            credentials_file=data_dir / "tokens.json",
        )

    def public(self) -> dict:
        """Safe for unauthenticated browser metadata: no secrets, no filesystem paths."""
        return {
            "provider": self.provider,
            "limits": {
                "max_image_bytes": self.max_image_bytes,
                "max_image_pixels": self.max_image_pixels,
                "max_image_dimension": self.max_image_dimension,
                "max_annotations": self.max_annotations,
            },
            "max_attempts": self.max_attempts,
        }


def _load_agent_tokens(default_shared: str) -> tuple[dict[str, str], str]:
    """Return (token -> agent id, shared token) without logging secret values."""
    mapping: dict[str, str] = {}
    raw_map = os.environ.get("EMAGR_AGENT_TOKENS", "")
    if raw_map:
        try:
            parsed = json.loads(raw_map)
            if isinstance(parsed, dict):
                mapping = {str(k): str(v) for k, v in parsed.items() if k and v}
        except ValueError as exc:
            raise ValueError("EMAGR_AGENT_TOKENS must be a JSON object") from exc
    shared = os.environ.get("EMAGR_AGENT_TOKEN", default_shared)
    token_file = os.environ.get("EMAGR_AGENT_TOKEN_FILE", "")
    if token_file:
        try:
            shared = Path(token_file).expanduser().read_text().strip()
        except OSError as exc:
            raise ValueError("EMAGR_AGENT_TOKEN_FILE could not be read") from exc
    return mapping, shared


def _load_owner_token(default_admin: str) -> str:
    """Owner pairing credential; defaults to the admin token when unset."""
    path = os.environ.get("EMAGR_OWNER_TOKEN_FILE", "")
    if path:
        try:
            return Path(path).expanduser().read_text().strip()
        except OSError as exc:
            raise ValueError("EMAGR_OWNER_TOKEN_FILE could not be read") from exc
    return os.environ.get("EMAGR_OWNER_TOKEN", default_admin)


def _load_or_create_tokens(data_dir: Path) -> dict:
    """Generate dev credentials on first run; file is 0600 and values are never logged."""
    path = data_dir / "tokens.json"
    if path.exists():
        try:
            value = json.loads(path.read_text())
            if isinstance(value, dict) and value.get("agent_token") and value.get("admin_token"):
                return value
        except (ValueError, OSError):
            pass
    tokens = {"agent_token": secrets.token_urlsafe(32), "admin_token": secrets.token_urlsafe(32)}
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(tokens, handle, indent=2)
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    return tokens

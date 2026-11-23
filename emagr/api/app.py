"""Thin HTTP API: validate request, call a service, translate result to a response."""
from __future__ import annotations

import hmac
import ipaddress
import json
import re
import secrets
import sqlite3
import threading
import uuid
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

from .. import __version__
from ..core.errors import (AuthenticationError, AuthorizationError, EmagrError,
                           InvalidRequest, JobConflict, NotFound)
from ..providers.cloudflare import CloudflareProvider
from ..providers.http import HttpProvider, MockProvider
from ..storage.blobs import BlobStore
from ..storage.database import Database
from ..storage.repository import Repository
from .auth import Principal, authenticate, parse_cookies
from .events import EventBus
from .service import EmagrService

CSP = ("default-src 'self'; connect-src 'self'; img-src 'self' data: blob:; "
       "script-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'; "
       "base-uri 'none'; frame-ancestors 'none'; form-action 'self'")

_ID = r"([a-f0-9]{32})"
_NUM = r"([0-9]+)"


def _task_fields(body: dict) -> tuple[str, str | None]:
    """Validate explicit execution type and agent assignment."""
    execution_type = body.get("execution_type", "provider_edit")
    if execution_type not in ("provider_edit", "agent_task"):
        raise InvalidRequest("execution_type must be provider_edit or agent_task")
    agent = body.get("assigned_agent_id")
    if execution_type == "agent_task":
        if not isinstance(agent, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", agent):
            raise InvalidRequest("agent_task requires a valid assigned_agent_id")
        return execution_type, agent
    return execution_type, None


def build_service(cfg, provider=None):
    db = Database(cfg.db_path)
    blobs = BlobStore(cfg.blob_dir)
    repo = Repository(db, blobs, event_history_limit=cfg.event_history_limit)
    bus = EventBus(repo, cfg)
    if provider is None:
        provider = _default_provider(cfg)
    service = EmagrService(cfg, repo, provider, bus)
    return {"cfg": cfg, "db": db, "repo": repo, "bus": bus,
            "provider": provider, "service": service}


def _default_provider(cfg):
    if cfg.provider == "cloudflare":
        return CloudflareProvider(timeout=cfg.provider_timeout_seconds)
    if cfg.provider == "http":
        return HttpProvider(cfg.adapter_url, cfg.adapter_token, cfg.provider_timeout_seconds)
    return MockProvider()


def _is_loopback_peer(peer: str) -> bool:
    try:
        return ipaddress.ip_address(peer).is_loopback
    except ValueError:
        return False


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Emagr/" + __version__

    @property
    def deps(self) -> dict:
        return self.server.deps

    def log_message(self, fmt, *args):
        return  # structured logging only; never log request bodies or query credentials

    def _headers(self, status: int, length: int, mime: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def respond(self, status: int, data, extra: dict | None = None) -> None:
        body = json.dumps(data, default=str).encode()
        self._headers(status, len(body), "application/json", extra)

        self.wfile.write(body)

    def raw(self, status: int, body: bytes, mime: str) -> None:
        self._headers(status, len(body), mime)
        self.wfile.write(body)

    def body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise InvalidRequest("invalid Content-Length") from exc
        if length < 1 or length > self.deps["cfg"].max_request_bytes:
            raise InvalidRequest("invalid request size", status=413)
        try:
            value = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeDecodeError) as exc:
            raise InvalidRequest("invalid JSON") from exc
        if not isinstance(value, dict):
            raise InvalidRequest("JSON object required")
        return value

    @staticmethod
    def require(principal: Principal, *roles: str) -> None:
        if not principal.allows(*roles):
            raise AuthorizationError("insufficient scope for this operation")

    def do_GET(self):
        self.handle_method("GET")

    def do_POST(self):
        self.handle_method("POST")

    def do_PUT(self):
        self.handle_method("PUT")

    def do_DELETE(self):
        self.handle_method("DELETE")

    def handle_method(self, method: str) -> None:
        try:
            self.dispatch(method)
        except EmagrError as exc:
            self.respond(exc.status, exc.as_dict())
        except sqlite3.IntegrityError:
            self.respond(409, {"code": "job_conflict", "error": "concurrent edit conflict"})
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as exc:
            self.respond(500, {"code": "internal_error", "error": "internal server error",
                               "type": type(exc).__name__})

    def dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        cfg = self.deps["cfg"]
        service = self.deps["service"]
        principal = authenticate(method, self.headers, cfg, path)

        if method == "GET" and (path.startswith("/web/") or path.startswith("/assets/")):
            return self._static(cfg, path)

        if method == "GET" and path == "/":
            html = cfg.web_path.read_bytes()
            session = csrf = None
            if cfg.trust_localhost:
                peer = self.client_address[0]
                if _is_loopback_peer(peer):
                    session, csrf = cfg.sessions.create()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Emagr-Pairing-Required", "0" if session else "1")
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            if session:
                self.send_header("Set-Cookie", f"emagr_session={session}; HttpOnly; SameSite=Strict; Path=/")
                self.send_header("Set-Cookie", f"emagr_csrf={csrf}; SameSite=Strict; Path=/")
            self.end_headers()
            self.wfile.write(html)
            return

        if method == "GET" and path == "/v1/session":
            cookies = parse_cookies(self.headers.get("Cookie", ""))
            session_id = cookies.get("emagr_session", "")
            csrf_cookie = cookies.get("emagr_csrf", "")
            ok = cfg.sessions.verify(session_id, csrf_cookie)
            return self.respond(200, {"authenticated": ok,
                                      "csrf": csrf_cookie if ok else "",
                                      "pairing_required": not cfg.trust_localhost})

        if method == "POST" and path == "/v1/session":
            body = self.body()
            supplied = body.get("owner_token", "")
            if not cfg.owner_token or not isinstance(supplied, str) or \
                    not hmac.compare_digest(supplied, cfg.owner_token):
                raise AuthenticationError("invalid owner credential")
            session, csrf = cfg.sessions.create()
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Set-Cookie", f"emagr_session={session}; HttpOnly; SameSite=Strict; Path=/")
            self.send_header("Set-Cookie", f"emagr_csrf={csrf}; SameSite=Strict; Path=/")
            payload = json.dumps({"authenticated": True, "csrf": csrf}).encode()
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        if method == "POST" and path == "/v1/session/logout":
            cookies = parse_cookies(self.headers.get("Cookie", ""))
            cfg.sessions.revoke(cookies.get("emagr_session", ""))
            return self.respond(200, {"authenticated": False})

        if method == "GET" and path == "/healthz":
            return self.respond(200, {"status": "ok", "service": "emagr", "version": __version__})
        if method == "GET" and path == "/readyz":
            service.repo.max_event_seq()
            return self.respond(200, {"ready": True, "database": "ok",
                                      "provider": service.providers()[0]["provider_id"]})
        if method == "GET" and path == "/v1/config":
            return self.respond(200, cfg.public())
        if method == "GET" and path == "/v1/providers":
            return self.respond(200, {"providers": service.providers()})

        if method == "GET" and path == "/v1/events/stream":
            return self._stream(parse_qs(parsed.query), principal)
        if method == "GET" and path == "/v1/events":
            after = int(parse_qs(parsed.query).get("after", ["0"])[0])
            return self.respond(200, {"events": service.repo.list_events(after=after, limit=200)})

        if path in ("/v1/artifacts", "/v1/images") and method == "GET":
            return self.respond(200, {"images": service.list_artifacts(),
                                      "artifacts": service.list_artifacts()})
        if path in ("/v1/artifacts/import", "/v1/images/import") and method == "POST":
            body = self.body()
            return self.respond(201, service.import_image(body.get("data_url"),
                                                          body.get("prompt", "")))
        if path in ("/v1/artifacts/generate", "/v1/images/generate") and method == "POST":
            body = self.body()
            return self.respond(201, service.generate_image(
                body.get("prompt"), body.get("size", "1024x1024")))

        match = re.fullmatch(r"/v1/(?:artifacts|images)/" + _ID + r"/annotations", path)
        if match and method in ("GET", "POST"):
            artifact_id = match.group(1)
            if method == "GET":
                return self.respond(200, service.get_annotations(artifact_id))
            body = self.body()
            number = body.get("revision")
            if not isinstance(number, int):
                raise InvalidRequest("integer revision required")
            return self.respond(201, {"annotations": service.add_annotations(
                artifact_id, number, body.get("annotations"))})

        match = re.fullmatch(r"/v1/(?:artifacts|images)/" + _ID + r"/revisions/?", path)
        if match and method == "GET":
            return self.respond(200, {"revisions": service.list_revisions(match.group(1))})

        match = re.fullmatch(r"/v1/(?:artifacts|images)/" + _ID + r"/revisions/" + _NUM, path)
        if match and method == "GET":
            raw, mime = service.revision_bytes(match.group(1), int(match.group(2)))
            return self.raw(200, raw, mime)

        match = re.fullmatch(r"/v1/(?:artifacts|images)/" + _ID + r"/edit", path)
        if match and method == "POST":
            return self._edit(match.group(1), principal, self.body())

        match = re.fullmatch(r"/v1/(?:artifacts|images)/" + _ID + r"/submissions", path)
        if match and method == "POST":
            body = self.body()
            execution_type, assigned_agent = _task_fields(body)
            job = service.create_submission(match.group(1), body.get("revision"),
                                            body.get("annotation_ids"), body.get("idempotency_key"),
                                            execution_type=execution_type,
                                            assigned_agent_id=assigned_agent)
            return self.respond(201, job)

        match = re.fullmatch(r"/v1/(?:artifacts|images)/" + _ID, path)
        if match and method == "GET":
            return self.respond(200, service.get_artifact(match.group(1)))

        if path in ("/v1/submissions", "/v1/jobs") and method == "GET":
            return self.respond(200, {"submissions": service.list_jobs(),
                                      "jobs": service.list_jobs()})
        if path == "/v1/submissions" and method == "POST":
            body = self.body()
            execution_type, assigned_agent = _task_fields(body)
            job = service.create_submission(body.get("image_id", ""), body.get("revision"),
                                            body.get("annotation_ids"), body.get("idempotency_key"),
                                            execution_type=execution_type,
                                            assigned_agent_id=assigned_agent)
            return self.respond(201, job)

        match = re.fullmatch(r"/v1/(?:submissions|jobs)/" + _ID, path)
        if match and method == "GET":
            return self.respond(200, service.get_job(match.group(1)))

        match = re.fullmatch(r"/v1/(?:submissions|jobs)/" + _ID + r"/(events|claim|renew|release|cancel|process|publish)", path)
        if match:
            job_id, action = match.groups()
            if method == "GET" and action == "events":
                return self.respond(200, {"events": service.job_events(job_id)})
            if method != "POST":
                raise NotFound("not found")
            if action == "claim":
                return self.respond(200, service.claim_job(job_id, self._owner(principal)))
            if action == "renew":
                return self.respond(200, service.renew_job(job_id, self._owner(principal)))
            if action == "release":
                return self.respond(200, service.release_job(job_id, self._owner(principal)))
            if action == "cancel":
                return self.respond(200, service.cancel_job(job_id))
            if action == "publish":
                self.require(principal, "agent")
                body = self.body()
                return self.respond(201, service.publish_candidate(
                    job_id, self._owner(principal), body.get("data_url"),
                    body.get("parent_revision_id"), body.get("prompt", "")))
            # process: only the claimant starts a worker. A second caller always
            # receives the current status and starts nothing.
            owner = self._owner(principal)
            current = service.get_job(job_id)
            started = False
            if current["status"] in ("queued", "retry"):
                try:
                    current = service.claim_job(job_id, owner)
                    started = True
                except JobConflict:
                    current = service.get_job(job_id)
            if started and current["status"] == "processing" and \
                    current["execution_type"] == "provider_edit":
                threading.Thread(target=self._safe_execute, args=(current, owner),
                                 daemon=True).start()
            elif started and current["execution_type"] == "agent_task":
                # An agent_task must be worked by its assigned agent, not here.
                service.release_job(job_id, owner)
                current = service.get_job(job_id)
            return self.respond(202, {"job_id": job_id, "status": current["status"],
                                      "owner": current.get("lease_owner") or owner,
                                      "started": started})

        match = re.fullmatch(r"/v1/annotations/" + _ID + r"/(update|delete)", path)
        if match and method == "POST":
            body = self.body()
            annotation_id, action = match.groups()
            if action == "update":
                return self.respond(200, service.update_annotation(annotation_id,
                                                                   comment=body.get("comment")))
            return self.respond(200, service.delete_annotation(annotation_id))

        match = re.fullmatch(r"/v1/revisions/" + _ID + r"/branch", path)
        if match and method == "POST":
            self.require(principal, "human")
            body = self.body()
            force = body.get("force", False)
            if not isinstance(force, bool):
                raise InvalidRequest("force must be a boolean")
            result = service.branch_revision(
                match.group(1), force=force,
                fork_owner=body.get("fork_owner"),
                expected_head=body.get("expected_head"))
            return self.respond(201, result)

        match = re.fullmatch(r"/v1/revisions/" + _ID + r"/(accept|reject|restore)", path)
        if match and method == "POST":
            self.require(principal, "human")
            revision_id, action = match.groups()
            fn = {"accept": service.accept_candidate, "reject": service.reject_candidate,
                  "restore": service.restore_revision}[action]
            return self.respond(200, fn(revision_id, principal))

        match = re.fullmatch(r"/v1/revisions/" + _ID + r"/compare/" + _ID, path)
        if match and method == "GET":
            return self.respond(200, service.compare_revisions(*match.groups()))

        if path == "/v1/agents/register" and method == "POST":
            body = self.body()
            agent_id = body.get("agent_id", uuid.uuid4().hex)
            service.repo.register_agent(agent_id, body.get("name", "agent"),
                                        body.get("capabilities", []), body.get("harness", "generic"))
            return self.respond(200, {"agent_id": agent_id})

        raise NotFound("not found")

    def _static(self, cfg, path: str) -> None:
        prefix = path.split("/", 2)[1]  # "web" or "assets"
        rel = path[len(prefix) + 2:]  # strip leading /web/ or /assets/
        root = cfg.web_path.parent.resolve()
        target = (root / rel).resolve()
        if root != target and root not in target.parents:
            raise NotFound("asset not found")
        if not target.is_file():
            raise NotFound("asset not found")
        mime = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
                ".html": "text/html; charset=utf-8", ".svg": "image/svg+xml",
                ".png": "image/png", ".json": "application/json"}.get(
                    target.suffix.lower(), "application/octet-stream")
        self.raw(200, target.read_bytes(), mime)

    def _owner(self, principal: Principal) -> str:
        # Identity is established by the bearer credential or human session.
        # Caller-supplied headers never establish agent identity.
        if principal.role == "agent" and not principal.identity:
            raise AuthorizationError("agent identity is missing from credentials")
        return principal.identity or principal.role

    def _safe_execute(self, job, owner) -> None:
        try:
            self.deps["service"].execute_job(job, owner)
        except Exception:
            pass  # error already recorded durably on the job

    def _edit(self, artifact_id: str, principal: Principal, body: dict):
        service = self.deps["service"]
        number = body.get("revision")
        ids = body.get("annotation_ids")
        if not isinstance(number, int) or not isinstance(ids, list) or not ids:
            raise InvalidRequest("revision and annotation_ids required")
        job = service.create_submission(artifact_id, number, ids,
                                        execution_type="provider_edit")
        owner = self._owner(principal)
        claimed = service.claim_job(job["id"], owner)
        result = service.execute_job(claimed, owner)
        return self.respond(201, service.get_artifact(artifact_id))

    def _stream(self, query: dict, principal: Principal) -> None:
        cfg = self.deps["cfg"]
        bus = self.deps["bus"]
        try:
            after = int(query.get("after", ["0"])[0])
            last_event_id = self.headers.get("Last-Event-ID")
            if last_event_id and last_event_id.isdigit():
                after = max(after, int(last_event_id))
        except ValueError as exc:
            raise InvalidRequest("invalid event id") from exc
        subscriber_id = uuid.uuid4().hex
        subscriber = bus.subscribe(after, subscriber_id)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        try:
            for event in bus.replay(after):
                if event.get("type") == "resync":
                    self.wfile.write((f"id: {event['seq']}\nevent: resync\ndata: " +
                                      json.dumps(event["data"]) + "\n\n").encode())
                else:
                    self.wfile.write(
                        f"id: {event['seq']}\nevent: {event.get('type','message')}\n"
                        f"data: {json.dumps(event)}\n\n".encode())
            self.wfile.flush()
            for frame in bus.frames(subscriber):
                self.wfile.write(frame.encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            bus.unsubscribe(subscriber_id)
            self.close_connection = True

"""Shared test harness: temp data dir, injected provider, real HTTP server."""
from __future__ import annotations

import base64
import io
import json
import os
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

from PIL import Image

from emagr.api.app import Handler, build_service
from emagr.config import Config


def png_bytes(color=(255, 0, 0, 255), size=(64, 64)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGBA", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def mask_bytes(size=(64, 64), box=(8, 8, 24, 24)) -> bytes:
    image = Image.new("L", size, 0)
    for x in range(box[0], box[2]):
        for y in range(box[1], box[3]):
            image.putpixel((x, y), 255)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def data_url(raw: bytes, mime: str = "image/png") -> str:
    return f"data:{mime};base64,{base64.b64encode(raw).decode()}"


class ServiceTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self._env_keys = ("EMAGR_DATA_DIR", "EMAGR_PROVIDER", "CLOUDFLARE_ACCOUNT_ID",
                          "CLOUDFLARE_API_TOKEN")
        self._env_snapshot = {k: os.environ.get(k) for k in self._env_keys}
        self.addCleanup(self._restore_env)
        os.environ["EMAGR_DATA_DIR"] = self.temp.name
        os.environ["EMAGR_PROVIDER"] = "mock"
        self.cfg = Config.from_env(Path(self.temp.name))
        self.deps = build_service(self.cfg)
        self.service = self.deps["service"]
        self.repo = self.deps["repo"]

    def _restore_env(self):
        for key, value in self._env_snapshot.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def asset(self) -> dict:
        return self.service.import_image(data_url(png_bytes()), "unit-test image")

    def annotation(self, artifact_id: dict | str, revision: int = 1) -> dict:
        artifact_id = artifact_id["id"] if isinstance(artifact_id, dict) else artifact_id
        return self.service.add_annotations(
            artifact_id, revision,
            [{"comment": "change selected region", "mask_data_url": data_url(mask_bytes())}])[0]

    def branch(self, revision_id: str, **kwargs) -> dict:
        artifact_id = self.repo.get_revision(revision_id)["artifact_id"]
        current = self.repo.get_artifact(artifact_id)
        kwargs.setdefault("expected_head",
                          current["branch_head_revision_id"] or current["accepted_revision_id"])
        return self.service.branch_revision(revision_id, **kwargs)


class _AuthedConnection(HTTPConnection):
    def __init__(self, *args, cookie="", **kwargs):
        super().__init__(*args, **kwargs)
        self._cookie = cookie

    def request(self, method, url, body=None, headers=None, *, encode_chunked=False):
        headers = dict(headers or {})
        if not any(k.lower() == "authorization" for k in headers) and \
                not any(k.lower() == "cookie" for k in headers) and self._cookie:
            headers["Cookie"] = self._cookie
        super().request(method, url, body=body, headers=headers,
                        encode_chunked=encode_chunked)


class HttpTestCase(ServiceTestCase):
    def setUp(self):
        super().setUp()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.deps = self.deps
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)
        self.session_cookie, self.session_cookies = self._new_cookie()

    def _new_cookie(self) -> str:
        conn = HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            payload = json.dumps({"owner_token": self.cfg.owner_token}).encode()
            conn.request("POST", "/v1/session", payload,
                         {"Content-Type": "application/json"})
            response = conn.getresponse()
            self.assertEqual(response.status, 201, response.read())
            cookies = {}
            for name, value in response.getheaders():
                if name.lower() == "set-cookie":
                    key, _, val = value.split(";", 1)[0].partition("=")
                    cookies[key] = val
            self.assertIn("emagr_session", cookies)
            self.assertIn("emagr_csrf", cookies)
            return "; ".join(f"{k}={v}" for k, v in cookies.items()), cookies
        finally:
            conn.close()

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def connection(self) -> HTTPConnection:
        conn = _AuthedConnection("127.0.0.1", self.port, timeout=10,
                                 cookie=self.session_cookie)
        self.addCleanup(conn.close)
        return conn

    def browser_headers(self) -> dict:
        """Obtain CSRF cookies exactly as the real workspace does on GET /."""
        cookie_header, cookies = self._new_cookie()
        return {"Content-Type": "application/json", "Cookie": cookie_header,
                "X-CSRF-Token": cookies["emagr_csrf"]}

    def post_json(self, conn, path, body, headers=None):
        merged = dict(self.browser_headers())
        merged.update(headers or {})
        conn.request("POST", path, __import__("json").dumps(body), merged)
        response = conn.getresponse()
        try:
            return response.status, response.read()
        finally:
            pass

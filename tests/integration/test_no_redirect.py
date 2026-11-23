"""Two-server regression: bearer tokens never survive a redirect."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


class _Redirector(BaseHTTPRequestHandler):
    target = ""

    def _reply(self):
        self.send_response(302)
        self.send_header("Location", self.target + "/capture")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = _reply
    do_POST = _reply

    def log_message(self, *args):
        pass


class _Capture(BaseHTTPRequestHandler):
    seen = []

    def _reply(self):
        self.seen.append(self.headers.get("Authorization"))
        payload = json.dumps({"ok": True}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _reply
    do_POST = _reply

    def log_message(self, *args):
        pass


def _load(path, name, extra_modules=None):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, extra_modules or {}):
        spec.loader.exec_module(module)
    return module


class RedirectTokenTests(unittest.TestCase):
    def setUp(self):
        _Capture.seen = []
        self.capture = ThreadingHTTPServer(("127.0.0.1", 0), _Capture)
        self.redirector = ThreadingHTTPServer(("127.0.0.1", 0), _Redirector)
        _Redirector.target = f"http://127.0.0.1:{self.capture.server_port}"
        for server in (self.capture, self.redirector):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.shutdown)
            self.addCleanup(server.server_close)
        self.saved = {k: os.environ.get(k) for k in
                      ("EMAGR_URL", "EMAGR_AGENT_TOKEN", "EMAGR_AGENT_TOKEN_FILE")}
        os.environ["EMAGR_URL"] = f"http://127.0.0.1:{self.redirector.server_port}"
        os.environ["EMAGR_AGENT_TOKEN"] = "unit-test-bearer"
        os.environ.pop("EMAGR_AGENT_TOKEN_FILE", None)

    def tearDown(self):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    @staticmethod
    def _imagegen_module():
        module = types.ModuleType("agent.image_gen_provider")
        module.DEFAULT_ASPECT_RATIO = "square"
        module.ImageGenProvider = type("ImageGenProvider", (), {})
        module.resolve_aspect_ratio = lambda value: value
        module.save_b64_image = lambda *a, **k: ""
        module.success_response = lambda **kw: kw
        module.error_response = lambda **kw: kw
        return _load(ROOT / "hermes_plugins/image_gen/image_primitive/__init__.py",
                     "redirect_imagegen", {"agent": types.ModuleType("agent"),
                                          "agent.image_gen_provider": module})

    def test_authenticated_clients_reject_redirects_without_forwarding_token(self):
        imagegen = self._imagegen_module()
        feedback = _load(ROOT / "hermes_plugins/image_primitive/__init__.py", "redirect_feedback")
        bridge = _load(ROOT / "hermes_tool.py", "redirect_bridge")
        calls = (
            lambda: imagegen.service("/healthz"),
            lambda: feedback.api("/healthz"),
            lambda: bridge.request("/healthz"),
        )
        for call in calls:
            with self.assertRaises(RuntimeError) as caught:
                call()
            self.assertIn("redirect", str(caught.exception).lower())
        self.assertEqual(_Capture.seen, [])


if __name__ == "__main__":
    unittest.main()

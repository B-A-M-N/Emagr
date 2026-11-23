"""Installed-provider integration: authenticated generation and binary retrieval."""
from __future__ import annotations

import base64
import importlib.util
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from tests._helpers import HttpTestCase

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "hermes_plugins/image_gen/image_primitive/__init__.py"


class ImageGenProviderTests(HttpTestCase):
    def setUp(self):
        super().setUp()
        self.saved = {k: os.environ.get(k) for k in
                      ("EMAGR_URL", "EMAGR_AGENT_TOKEN", "EMAGR_AGENT_TOKEN_FILE")}
        os.environ["EMAGR_URL"] = f"http://127.0.0.1:{self.port}"
        os.environ["EMAGR_AGENT_TOKEN"] = self.cfg.agent_token
        os.environ.pop("EMAGR_AGENT_TOKEN_FILE", None)
        self.provider_temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.provider_temp.cleanup)

        def save_b64_image(data, *, prefix="image", extension="png", **_):
            path = Path(self.provider_temp.name) / f"{prefix}.{extension}"
            path.write_bytes(base64.b64decode(data))
            return str(path)

        module = types.ModuleType("agent.image_gen_provider")
        module.DEFAULT_ASPECT_RATIO = "square"
        module.ImageGenProvider = type("ImageGenProvider", (), {})
        module.resolve_aspect_ratio = lambda value: value
        module.save_b64_image = save_b64_image
        module.success_response = lambda **kw: {"success": True, **kw}
        module.error_response = lambda **kw: {"success": False, **kw}
        package = types.ModuleType("agent")
        with patch.dict(sys.modules, {"agent": package, "agent.image_gen_provider": module}):
            spec = importlib.util.spec_from_file_location("installed_image_gen", PLUGIN)
            self.provider_module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.provider_module)
        self.provider = self.provider_module.PrimitiveImageGenProvider()

    def tearDown(self):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        super().tearDown()

    def test_generate_retrieves_writable_image_with_bearer(self):
        result = self.provider.generate("a red cube")
        self.assertTrue(result["success"], result)
        path = Path(result["image"])
        self.assertTrue(path.is_file())
        with Image.open(path) as image:
            self.assertGreater(image.width, 0)
            self.assertGreater(image.height, 0)

    def test_generate_without_token_fails_cleanly(self):
        os.environ.pop("EMAGR_AGENT_TOKEN", None)
        result = self.provider.generate("a red cube")
        self.assertFalse(result["success"])
        self.assertIn("token", result["error"].lower())

    def test_binary_download_is_authenticated_only(self):
        artifact = self.service.generate_image("binary auth", "64x64")
        path = artifact["url"]
        binary, mime = self.provider_module.service(path, binary=True)
        self.assertEqual(mime, "image/png")
        self.assertTrue(binary.startswith(b"\x89PNG"))
        os.environ.pop("EMAGR_AGENT_TOKEN", None)
        with self.assertRaises(RuntimeError):
            self.provider_module.service(path, binary=True)

    def test_binary_download_rejects_arbitrary_url(self):
        with self.assertRaises(ValueError):
            self.provider_module.artifact_image_path("https://untrusted.example/image.png")

    def test_token_file_reader_enforces_permissions(self):
        token_path = Path(self.provider_temp.name) / "agent_token"
        token_path.write_text(self.cfg.agent_token)
        token_path.chmod(0o600)
        os.environ["EMAGR_AGENT_TOKEN_FILE"] = str(token_path)
        os.environ.pop("EMAGR_AGENT_TOKEN", None)
        self.assertEqual(self.provider_module.token(), self.cfg.agent_token)
        token_path.chmod(0o644)
        with self.assertRaisesRegex(RuntimeError, "group/world readable"):
            self.provider_module.token()


if __name__ == "__main__":
    unittest.main()

"""Configuration consistency for pairing and trusted-localhost mode."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from emagr.api.app import _is_loopback_peer
from emagr.config import Config


class ConfigBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.keys = ("EMAGR_DATA_DIR", "EMAGR_ADMIN_TOKEN", "EMAGR_OWNER_TOKEN",
                     "EMAGR_OWNER_TOKEN_FILE", "EMAGR_TRUST_LOCALHOST", "EMAGR_HOST",
                     "EMAGR_PROVIDER")
        self.saved = {key: os.environ.get(key) for key in self.keys}
        for key in self.keys:
            os.environ.pop(key, None)
        os.environ["EMAGR_DATA_DIR"] = self.temp.name
        os.environ["EMAGR_PROVIDER"] = "mock"

    def tearDown(self):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_admin_override_is_default_owner_token(self):
        os.environ["EMAGR_ADMIN_TOKEN"] = "synthetic-admin-token"
        config = Config.from_env()
        self.assertEqual(config.admin_token, "synthetic-admin-token")
        self.assertEqual(config.owner_token, "synthetic-admin-token")

    def test_explicit_owner_token_retains_precedence(self):
        os.environ["EMAGR_ADMIN_TOKEN"] = "synthetic-admin-token"
        os.environ["EMAGR_OWNER_TOKEN"] = "synthetic-owner-token"
        config = Config.from_env()
        self.assertEqual(config.owner_token, "synthetic-owner-token")

    def test_trusted_localhost_rejects_non_loopback_listener(self):
        os.environ["EMAGR_TRUST_LOCALHOST"] = "1"
        os.environ["EMAGR_HOST"] = "0.0.0.0"
        with self.assertRaisesRegex(ValueError, "loopback"):
            Config.from_env()

    def test_trusted_localhost_accepts_loopback_listener(self):
        os.environ["EMAGR_TRUST_LOCALHOST"] = "1"
        os.environ["EMAGR_HOST"] = "127.0.0.1"
        self.assertTrue(Config.from_env().trust_localhost)

    def test_peer_loopback_check(self):
        self.assertTrue(_is_loopback_peer("127.0.0.1"))
        self.assertTrue(_is_loopback_peer("::1"))
        self.assertFalse(_is_loopback_peer("192.168.1.20"))
        self.assertFalse(_is_loopback_peer("untrusted.example"))


if __name__ == "__main__":
    unittest.main()

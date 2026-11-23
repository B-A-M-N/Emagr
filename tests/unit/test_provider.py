"""Provider contract and credential-hygiene tests (fake credentials only)."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from emagr.core.errors import ProviderUnavailable
from emagr.providers.cloudflare import CloudflareProvider
from emagr.providers.base import validate_operation
from emagr.providers.credentials import load_credentials

FAKE_TOKEN = "FAKE_TOKEN_DO_NOT_USE_1234567890"
FAKE_ACCOUNT = "a" * 32


class ProviderTests(unittest.TestCase):
    def test_capabilities_reject_unsupported_operations(self):
        caps = CloudflareProvider(account=FAKE_ACCOUNT, token=FAKE_TOKEN).capabilities
        self.assertTrue(caps.supports_editing)
        self.assertEqual(caps.max_reference_images, 4)
        with self.assertRaises(ValueError):
            validate_operation(caps, "edit", "100x100", reference_count=1)
        with self.assertRaises(ValueError):
            validate_operation(caps, "generate", "1024x1024", reference_count=5)

    def test_http_error_never_echoes_credentials(self):
        provider = CloudflareProvider(account=FAKE_ACCOUNT, token=FAKE_TOKEN)
        body = json.dumps({"errors": ["token " + FAKE_TOKEN + " account " + FAKE_ACCOUNT]}).encode()
        error = urllib.error.HTTPError("https://example.invalid", 400, "bad", {}, io.BytesIO(body))
        with patch.object(provider, "_urlopen", side_effect=error):
            with self.assertRaises(ProviderUnavailable) as caught:
                provider.generate("owl", "1024x1024")
        message = str(caught.exception)
        self.assertNotIn(FAKE_TOKEN, message)
        self.assertNotIn(FAKE_ACCOUNT, message)
        self.assertIn("[redacted]", message)

    def test_inference_error_never_echoes_credentials(self):
        provider = CloudflareProvider(account=FAKE_ACCOUNT, token=FAKE_TOKEN)
        response = io.BytesIO(json.dumps({"success": False,
                                          "errors": [FAKE_TOKEN]}).encode())
        with patch.object(provider, "_urlopen", return_value=response):
            with self.assertRaises(ProviderUnavailable) as caught:
                provider.generate("owl", "1024x1024")
        self.assertNotIn(FAKE_TOKEN, str(caught.exception))

    def test_opt_in_loader_parses_plain_and_keyed_files_without_echo(self):
        with tempfile.TemporaryDirectory() as temp:
            plain = Path(temp) / "plain.txt"
            plain.write_text(f"ID\n{FAKE_ACCOUNT} CF\n{FAKE_TOKEN}\n")
            self.assertEqual(load_credentials(plain), (FAKE_ACCOUNT, FAKE_TOKEN))
            keyed = Path(temp) / "keyed.txt"
            keyed.write_text(f"CLOUDFLARE_ACCOUNT_ID={FAKE_ACCOUNT}\nCLOUDFLARE_API_TOKEN={FAKE_TOKEN}\n")
            self.assertEqual(load_credentials(keyed), (FAKE_ACCOUNT, FAKE_TOKEN))

            bad = Path(temp) / "bad.txt"
            bad.write_text("nothing usable here")
            with self.assertRaises(ProviderUnavailable) as caught:
                load_credentials(bad)
            self.assertNotIn("nothing usable here", str(caught.exception))

            with patch.dict(os.environ, {"EMAGR_CF_CREDENTIALS_FILE": str(plain)}):
                provider = CloudflareProvider(account="", token="")
            self.assertTrue(provider.configured)
            self.assertNotIn(FAKE_TOKEN, repr(provider.capabilities.as_dict()))


if __name__ == "__main__":
    unittest.main()

"""P0.5 acceptance: Host, Origin, Content-Type, CSRF and credential scope."""
from __future__ import annotations

import unittest

from emagr.core.errors import AuthenticationError, AuthorizationError, UnsupportedMediaType
from emagr.api.auth import authenticate, check_host
from tests._helpers import ServiceTestCase


class SecurityUnitTests(ServiceTestCase):
    def test_host_allowlist(self):
        check_host({"Host": "127.0.0.1:8769"}, self.cfg)
        with self.assertRaises(AuthenticationError):
            check_host({"Host": "evil.example"}, self.cfg)

    def test_content_type_enforced(self):
        with self.assertRaises(UnsupportedMediaType):
            authenticate("POST", {"Host": "127.0.0.1", "Content-Type": "text/plain",
                                  "Origin": "http://127.0.0.1:8769"}, self.cfg)

    def test_same_origin_on_dynamic_port_accepted(self):
        session, csrf = self.cfg.sessions.create()
        principal = authenticate("POST", {
            "Host": "127.0.0.1:9900", "Content-Type": "application/json",
            "Origin": "http://127.0.0.1:9900",
            "Cookie": f"emagr_session={session}; emagr_csrf={csrf}",
            "X-CSRF-Token": csrf}, self.cfg)
        self.assertEqual(principal.role, "human")

    def test_untrusted_origin_rejected(self):
        with self.assertRaises(AuthorizationError):
            authenticate("POST", {"Host": "127.0.0.1", "Content-Type": "application/json",
                                  "Origin": "https://untrusted.example",
                                  "X-CSRF-Token": "x", "Cookie": "emagr_csrf=x"}, self.cfg)

    def test_missing_csrf_rejected(self):
        with self.assertRaises(AuthenticationError):
            authenticate("POST", {"Host": "127.0.0.1", "Content-Type": "application/json"}, self.cfg)

    def test_agent_and_admin_scopes_separate(self):
        principal = authenticate("POST", {"Host": "127.0.0.1", "Content-Type": "application/json",
                                          "Authorization": "Bearer " + self.cfg.agent_token}, self.cfg)
        self.assertEqual(principal.role, "agent")
        self.assertFalse(principal.allows("human"))
        self.assertTrue(principal.allows("agent"))


if __name__ == "__main__":
    unittest.main()

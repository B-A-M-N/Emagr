"""HTTP-level acceptance tests: real sockets, real headers, real SSE frames."""
from __future__ import annotations

import json
import socket
import threading
import time
import unittest

from emagr.providers.http import MockProvider
from tests._helpers import HttpTestCase, data_url, png_bytes


class HttpSecurityTests(HttpTestCase):
    def test_reproduced_cross_origin_simple_post_is_rejected_without_mutation(self):
        conn = self.connection()
        conn.request("POST", "/v1/images/import",
                     json.dumps({"data_url": data_url(png_bytes())}),
                     {"Content-Type": "text/plain", "Origin": "https://untrusted.example",
                      "Host": f"127.0.0.1:{self.port}"})
        response = conn.getresponse()
        body = json.loads(response.read())
        self.assertIn(response.status, (403, 415))
        self.assertEqual(body.get("code") in ("authorization_failed", "unsupported_media_type"), True)
        self.assertEqual(self.service.list_artifacts(), [])

    def test_unexpected_host_rejected(self):
        conn = self.connection()
        conn.request("POST", "/v1/images/import", "{}",
                     {"Content-Type": "application/json", "Host": "evil.example"})
        response = conn.getresponse()
        self.assertEqual(response.status, 401)
        self.assertEqual(self.service.list_artifacts(), [])

    def test_csrf_protected_browser_import_succeeds(self):
        conn = self.connection()
        status, raw = self.post_json(conn, "/v1/images/import",
                                     {"data_url": data_url(png_bytes()), "prompt": "browser import"})
        self.assertEqual(status, 201, raw)
        artifact = json.loads(raw)
        self.assertEqual(artifact["revision"], 1)
        self.assertEqual(len(self.service.list_artifacts()), 1)

    def test_agent_cannot_approve_revisions(self):
        conn = self.connection()
        headers = {"Content-Type": "application/json",
                   "Authorization": "Bearer " + self.cfg.agent_token}
        conn.request("POST", "/v1/revisions/" + "a" * 32 + "/accept", "{}", headers)
        response = conn.getresponse()
        self.assertEqual(response.status, 403)
        self.assertEqual(json.loads(response.read())["code"], "authorization_failed")

    def test_agent_cannot_branch_revision(self):
        artifact = self.asset()
        accepted = artifact["accepted_revision_id"]
        before = self.repo.get_artifact(artifact["id"])
        count_before = len(self.repo.list_revisions(artifact["id"]))
        conn = self.connection()
        conn.request("POST", "/v1/revisions/" + accepted + "/branch", "{}",
                     {"Content-Type": "application/json",
                      "Authorization": "Bearer " + self.cfg.agent_token})
        response = conn.getresponse()
        self.assertEqual(response.status, 403)
        self.assertEqual(json.loads(response.read())["code"], "authorization_failed")
        after = self.repo.get_artifact(artifact["id"])
        self.assertEqual(after["branch_head_revision_id"], before["branch_head_revision_id"])
        self.assertEqual(len(self.repo.list_revisions(artifact["id"])), count_before)

    def test_health_and_public_config_have_no_secrets(self):
        conn = self.connection()
        for path in ("/healthz", "/readyz", "/v1/config", "/v1/providers"):
            conn.request("GET", path)
            response = conn.getresponse()
            self.assertEqual(response.status, 200, path)
            body = response.read()
            self.assertNotIn(self.cfg.agent_token.encode(), body)
            self.assertNotIn(self.cfg.admin_token.encode(), body)
            self.assertIsNotNone(response.getheader("Content-Security-Policy"))


class SlowProvider:
    capabilities = MockProvider.capabilities
    configured = True

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()

    def generate(self, prompt, size):
        return MockProvider().generate(prompt, size)

    def edit(self, prompt, size, *, image_data_url, mask_data_url=None, geometry=None):
        self.started.set()
        self.release.wait(10)
        return image_data_url


class HttpResponsivenessTests(HttpTestCase):
    def test_stalled_provider_does_not_block_other_requests(self):
        slow = SlowProvider()
        self.deps["service"].provider = slow
        artifact = self.asset()
        annotation = self.annotation(artifact)
        job = self.service.create_submission(artifact["id"], 1, [annotation["id"]])
        claimed = self.service.claim_job(job["id"], "slow-owner")
        result = {}

        def work():
            try:
                result["job"] = self.service.execute_job(claimed, "slow-owner")
            except Exception as exc:
                result["error"] = exc

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        self.assertTrue(slow.started.wait(5))
        conn = self.connection()
        start = time.monotonic()
        conn.request("GET", "/v1/artifacts")
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        response.read()
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 2.0, f"read blocked for {elapsed:.2f}s during provider I/O")
        slow.release.set()
        thread.join(timeout=5)
        self.assertEqual(result["job"]["status"], "completed")


class SseTests(HttpTestCase):
    def _read_until(self, response, needle: str, limit: int = 40) -> str:
        collected = ""
        for _ in range(limit):
            line = response.fp.readline().decode(errors="replace")
            if not line:
                break
            collected += line
            if needle in collected:
                return collected
        return collected

    def test_event_stream_delivers_artifact_created_and_replays_on_reconnect(self):
        conn = self.connection()
        conn.request("GET", "/v1/events/stream", headers={"Accept": "text/event-stream"})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertIn("text/event-stream", response.getheader("Content-Type"))

        producer = self.connection()
        status, raw = self.post_json(producer, "/v1/images/import",
                                     {"data_url": data_url(png_bytes()), "prompt": "sse import"})
        self.assertEqual(status, 201, raw)
        frame = self._read_until(response, "event: artifact.created")
        self.assertIn("event: artifact.created", frame)
        self.assertIn("id: ", frame)

        seq = int(frame.split("id: ", 1)[1].split("\n", 1)[0])
        self.assertGreater(seq, 0)
        conn.close()

        reconnect = self.connection()
        reconnect.request("GET", "/v1/events/stream",
                          headers={"Last-Event-ID": str(seq - 1), "Accept": "text/event-stream"})
        replay = reconnect.getresponse()
        frame2 = self._read_until(replay, "event: artifact.created")
        self.assertIn("event: artifact.created", frame2)
        reconnect.close()


if __name__ == "__main__":
    unittest.main()

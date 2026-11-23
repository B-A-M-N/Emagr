"""Adversarial HTTP regression: concurrent /process cannot start two workers."""
from __future__ import annotations

import json
import threading
import time
import unittest

from emagr.providers.http import MockProvider
from tests._helpers import HttpTestCase


class BlockingProvider:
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


class ProcessRaceTests(HttpTestCase):
    def test_concurrent_process_requests_start_only_one_worker(self):
        blocking = BlockingProvider()
        self.deps["service"].provider = blocking
        artifact = self.asset()
        annotation = self.annotation(artifact)
        job = self.service.create_submission(artifact["id"], 1, [annotation["id"]])

        results = {}

        def call(index):
            conn = self.connection()
            headers = self.browser_headers()
            conn.request("POST", f"/v1/jobs/{job['id']}/process", "{}", headers)
            response = conn.getresponse()
            results[index] = (response.status, json.loads(response.read()))

        threads = [threading.Thread(target=call, args=(i,)) for i in range(2)]
        for thread in threads:
            thread.start()
        self.assertTrue(blocking.started.wait(5))
        for thread in threads:
            thread.join(timeout=5)

        statuses = [results[i][1].get("started") for i in range(2)]
        self.assertEqual(sorted(map(str, statuses)), ["False", "True"])
        blocking.release.set()
        deadline = time.monotonic() + 5
        while self.repo.get_job(job["id"])["status"] == "processing" and \
                time.monotonic() < deadline:
            time.sleep(0.05)
        revisions = self.repo.list_revisions(artifact["id"])
        self.assertEqual(len(revisions), 2)  # accepted + exactly one candidate
        self.assertEqual(self.repo.get_job(job["id"])["status"], "completed")


class ReconnectBurstTests(HttpTestCase):
    def test_replay_truncation_emits_resync_marker(self):
        for i in range(240):
            self.repo.emit_event("job.progress", payload={"i": i})
        conn = self.connection()
        conn.request("GET", "/v1/events/stream?after=0",
                     headers={"Accept": "text/event-stream"})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        collected = ""
        progress = 0
        resync = False
        for _ in range(1000):
            line = response.fp.readline().decode(errors="replace")
            if not line:
                break
            collected += line
            if line.startswith("event: job.progress"):
                progress += 1
            if line.startswith("event: resync"):
                resync = True
            if resync and "reason" in collected:
                break
        conn.close()
        self.assertTrue(resync, collected[-500:])
        self.assertIn("replay_truncated", collected)
        self.assertGreater(progress, 0)

    def test_reconnect_after_500_events_replays_only_missing_events(self):
        for i in range(500):
            self.repo.emit_event("job.progress", payload={"i": i})
        conn = self.connection()
        conn.request("GET", "/v1/events/stream?after=490",
                     headers={"Accept": "text/event-stream"})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        collected = ""
        ids = []
        for _ in range(500):
            line = response.fp.readline().decode(errors="replace")
            if not line:
                break
            collected += line
            if line.startswith("id: "):
                ids.append(int(line[4:].strip()))
            if len(ids) >= 10:
                break
        conn.close()
        self.assertEqual(ids, list(range(491, 501)))
        self.assertNotIn("event: resync", collected)


if __name__ == "__main__":
    unittest.main()

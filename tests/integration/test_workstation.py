"""Workstation acceptance: assets, annotation editing, branching, progress events."""
from __future__ import annotations

import json
import unittest

from emagr.core.errors import RevisionConflict
from tests._helpers import HttpTestCase, data_url, mask_bytes


class WorkstationTests(HttpTestCase):
    def test_branch_head_is_editable_without_moving_acceptance(self):
        artifact = self.asset()
        original = artifact["accepted_revision_id"]
        branch = self.branch(original)
        current = self.repo.get_artifact(artifact["id"])
        self.assertEqual(current["branch_head_revision_id"], branch["id"])
        self.assertEqual(current["accepted_revision_id"], original)

        annotation = self.service.add_annotations(artifact["id"], branch["number"], [
            {"comment": "branch-only edit", "mask_data_url": data_url(mask_bytes())}])[0]
        self.assertEqual(annotation["revision_id"], branch["id"])
        job = self.service.create_submission(artifact["id"], branch["number"], [annotation["id"]])
        self.assertEqual(job["base_revision_id"], branch["id"])
        claimed = self.service.claim_job(job["id"], "branch-owner")
        self.assertEqual(self.service.execute_job(claimed, "branch-owner")["status"], "completed")

        after = self.repo.get_artifact(artifact["id"])
        self.assertEqual(after["accepted_revision_id"], original)
        self.assertNotEqual(after["branch_head_revision_id"], branch["id"])
        self.assertEqual(self.repo.get_revision(original)["status"], "accepted")

        stray = self.repo.add_revision(artifact_id=artifact["id"],
                                       blob_id=self.repo.get_revision(original)["blob_id"],
                                       status="candidate")
        with self.assertRaises(RevisionConflict):
            self.service.create_submission(artifact["id"], stray["number"], [annotation["id"]])

    def test_generation_records_provider_identity(self):
        created = self.service.generate_image("an owl")
        revision = self.service.list_revisions(created["id"])[0]
        self.assertEqual(revision["provider_id"], "mock")
        self.assertEqual(revision["model_id"], "simulated")

    def test_index_and_module_assets_are_served(self):
        conn = self.connection()
        conn.request("GET", "/")
        response = conn.getresponse()
        body = response.read()
        self.assertEqual(response.status, 200)
        self.assertIn(b'type="module"', body)
        self.assertIn(b'/web/src/app.js', body)

        conn2 = self.connection()
        conn2.request("GET", "/web/src/app.js")
        response2 = conn2.getresponse()
        self.assertEqual(response2.status, 200)
        self.assertIn("javascript", response2.getheader("Content-Type"))

        conn3 = self.connection()
        conn3.request("GET", "/web/%2e%2e/server.py")
        self.assertEqual(conn3.getresponse().status, 404)

    def test_annotation_can_be_edited_and_removed(self):
        artifact = self.asset()
        annotation = self.annotation(artifact)
        conn = self.connection()
        status, raw = self.post_json(conn, f"/v1/annotations/{annotation['id']}/update",
                                     {"comment": "revised instruction"})
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)["comment"], "revised instruction")

        conn2 = self.connection()
        status, raw = self.post_json(conn2, f"/v1/annotations/{annotation['id']}/delete", {})
        self.assertEqual(status, 200, raw)
        self.assertEqual(self.service.get_annotations(artifact["id"])["annotations"], [])

        types = [event["type"] for event in self.repo.list_events()]
        self.assertIn("annotation.updated", types)

    def test_branch_and_compare_revisions(self):
        artifact = self.asset()
        conn = self.connection()
        status, raw = self.post_json(conn, f"/v1/revisions/{artifact['accepted_revision_id']}/branch",
                                     {"expected_head": artifact["accepted_revision_id"]})
        self.assertEqual(status, 201, raw)
        branch = json.loads(raw)
        self.assertEqual(branch["status"], "candidate")
        self.assertEqual(branch["parent_revision_id"], artifact["accepted_revision_id"])

        conn2 = self.connection()
        conn2.request("GET", f"/v1/revisions/{artifact['accepted_revision_id']}/compare/{branch['id']}")
        response = conn2.getresponse()
        self.assertEqual(response.status, 200)
        comparison = json.loads(response.read())
        self.assertTrue(comparison["same_blob"])

    def test_agent_task_requires_assignment_and_creates_explicit_type(self):
        artifact = self.asset()
        annotation = self.annotation(artifact)
        conn = self.connection()
        status, raw = self.post_json(conn, f"/v1/artifacts/{artifact['id']}/submissions", {
            "revision": 1, "annotation_ids": [annotation["id"]],
            "execution_type": "agent_task"})
        self.assertEqual(status, 400, raw)
        self.assertEqual(json.loads(raw)["code"], "invalid_request")

        conn2 = self.connection()
        status, raw = self.post_json(conn2, f"/v1/artifacts/{artifact['id']}/submissions", {
            "revision": 1, "annotation_ids": [annotation["id"]],
            "execution_type": "agent_task", "assigned_agent_id": "external-agent"})
        self.assertEqual(status, 201, raw)
        job = json.loads(raw)
        self.assertEqual(job["execution_type"], "agent_task")
        self.assertEqual(job["assigned_agent_id"], "external-agent")

    def test_job_detail_endpoint(self):
        artifact = self.asset()
        annotation = self.annotation(artifact)
        job = self.service.create_submission(artifact["id"], 1, [annotation["id"]])
        conn = self.connection()
        conn.request("GET", f"/v1/jobs/{job['id']}")
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(response.read())["id"], job["id"])

    def test_job_progress_event_is_emitted(self):
        artifact = self.asset()
        annotation = self.annotation(artifact)
        job = self.service.create_submission(artifact["id"], 1, [annotation["id"]])
        claimed = self.service.claim_job(job["id"], "progress-owner")
        self.service.execute_job(claimed, "progress-owner")
        events = [event["type"] for event in self.repo.list_events()]
        self.assertIn("job.progress", events)
        self.assertIn("revision.candidate", events)


if __name__ == "__main__":
    unittest.main()

"""P0 regressions: authenticated human sessions, bound agent identity, leases."""
from __future__ import annotations

import json
import unittest
from http.client import HTTPConnection
from io import BytesIO

from PIL import Image, ImageDraw

from emagr.core.errors import AuthorizationError, InvalidGeneratedOutput, InvalidRequest, LeaseExpired
from tests._helpers import HttpTestCase, ServiceTestCase, data_url, mask_bytes, png_bytes


class HumanSessionTests(HttpTestCase):
    def _post_branch(self, conn, revision_id, headers=None, body=None):
        payload = json.dumps(body or {}).encode()
        merged = {"Content-Type": "application/json",
                  "X-CSRF-Token": self.session_cookies["emagr_csrf"]}
        merged.update(headers or {})
        conn.request("POST", f"/v1/revisions/{revision_id}/branch", payload, merged)
        response = conn.getresponse()
        return response.status, response.read(), response.getheaders()

    def test_workspace_root_does_not_grant_human_authority(self):
        artifact = self.asset()
        boot = HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(boot.close)
        boot.request("GET", "/")
        response = boot.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.read(), self.cfg.web_path.read_bytes())
        self.assertFalse(any(k.lower() == "set-cookie" for k, _ in response.getheaders()))
        conn = self.connection()
        status, raw, _ = self._post_branch(
            conn, artifact["accepted_revision_id"],
            headers={"Cookie": "", "X-CSRF-Token": ""},
            body={"expected_head": artifact["accepted_revision_id"]})
        self.assertEqual(status, 401, raw)

    def test_owner_pairing_requires_correct_credential(self):
        conn = self.connection()
        conn.request("POST", "/v1/session", "{\"owner_token\":\"wrong\"}",
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        self.assertEqual(response.status, 401)
        response.read()
        conn.request("POST", "/v1/session",
                     json.dumps({"owner_token": self.cfg.owner_token}),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        self.assertEqual(response.status, 201)
        paired = json.loads(response.read())
        self.assertTrue(paired["authenticated"])

    def test_fabricated_cookie_pair_is_not_authentication(self):
        artifact = self.asset()
        before = len(self.repo.list_revisions(artifact["id"]))
        conn = self.connection()
        status, raw, _ = self._post_branch(conn, artifact["accepted_revision_id"], {
            "Cookie": "emagr_session=forged; emagr_csrf=forged",
            "X-CSRF-Token": "forged",
        })
        self.assertEqual(status, 401, raw)
        self.assertEqual(len(self.repo.list_revisions(artifact["id"])), before)

    def test_anonymous_sensitive_read_is_rejected(self):
        self.asset()
        conn = HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("GET", "/v1/artifacts")
        response = conn.getresponse()
        self.assertEqual(response.status, 401)
        response.read()

    def test_revoked_session_is_rejected(self):
        session_id = self.session_cookies["emagr_session"]
        self.cfg.sessions.revoke(session_id)
        conn = self.connection()
        conn.request("GET", "/v1/artifacts")
        response = conn.getresponse()
        self.assertEqual(response.status, 401)
        response.read()

    def test_valid_session_mutation_succeeds(self):
        artifact = self.asset()
        conn = self.connection()
        status, raw, _ = self._post_branch(
            conn, artifact["accepted_revision_id"],
            body={"expected_head": artifact["accepted_revision_id"]})
        self.assertEqual(status, 201, raw)


class AgentIdentityTests(HttpTestCase):
    def _agent_task(self, assigned):
        artifact = self.asset()
        annotation = self.annotation(artifact)
        job = self.service.create_submission(
            artifact["id"], 1, [annotation["id"]],
            execution_type="agent_task", assigned_agent_id=assigned)
        return artifact, job

    def test_wrong_agent_cannot_claim(self):
        _, job = self._agent_task("agent-A")
        with self.assertRaises(AuthorizationError):
            self.service.claim_job(job["id"], "agent-B")
        claimed = self.service.claim_job(job["id"], "agent-A")
        self.assertEqual(claimed["lease_owner"], "agent-A")

    def test_x_agent_id_header_cannot_spoof_bearer_identity(self):
        _, job = self._agent_task(self.cfg.agent_id)
        conn = self.connection()
        headers = {"Content-Type": "application/json",
                   "Authorization": "Bearer " + self.cfg.agent_token,
                   "X-Agent-Id": "agent-A"}
        conn.request("POST", f"/v1/jobs/{job['id']}/claim", "{}", headers)
        response = conn.getresponse()
        self.assertEqual(response.status, 200, response.read())
        self.assertEqual(self.repo.get_job(job["id"])["lease_owner"], self.cfg.agent_id)


class LeaseAndPublicationTests(ServiceTestCase):
    def _claimed_job(self, execution_type="agent_task", assigned="owner-A"):
        artifact = self.asset()
        annotation = self.annotation(artifact)
        job = self.service.create_submission(
            artifact["id"], 1, [annotation["id"]],
            execution_type=execution_type, assigned_agent_id=assigned)
        return artifact, annotation, job, self.service.claim_job(job["id"], assigned)

    def test_expired_lease_cannot_complete_job(self):
        artifact, annotation, job, claimed = self._claimed_job("provider_edit")
        blob_id = self.repo.get_revision(artifact["accepted_revision_id"])["blob_id"]
        self.repo.commit_candidate(job["id"], "owner-A", claimed["fencing_token"],
                                   annotation["id"], 0,
                                   blob_id=blob_id, provider_id="mock", model_id="simulated",
                                   prompt="x", parent_revision_id=artifact["accepted_revision_id"])
        self.repo.db.connect().execute(
            "UPDATE jobs SET lease_expires_at='2000-01-01T00:00:00+00:00' WHERE id=?", (job["id"],))
        with self.assertRaises(LeaseExpired):
            self.repo.complete_job(job["id"], "owner-A",
                                   fencing_token=claimed["fencing_token"])
        self.assertEqual(self.repo.get_job(job["id"])["status"], "processing")

    def test_publish_rejects_outside_mask_change(self):
        _, _, job, _ = self._claimed_job()
        before = len(self.repo.list_revisions(self.repo.get_job(job["id"])["artifact_id"]))
        with self.assertRaises(InvalidGeneratedOutput):
            self.service.publish_candidate(
                job["id"], "owner-A", data_url(png_bytes(color=(0, 0, 255, 255))))
        artifact_id = self.repo.get_job(job["id"])["artifact_id"]
        self.assertEqual(len(self.repo.list_revisions(artifact_id)), before)

    @staticmethod
    def _altered(box, color=(0, 0, 255, 255)) -> bytes:
        image = Image.open(BytesIO(png_bytes())).convert("RGBA")
        ImageDraw.Draw(image).rectangle(box, fill=color)
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()

    def test_multi_annotation_publish_accepts_union_of_masks(self):
        artifact = self.asset()
        first = self.service.add_annotations(artifact["id"], 1, [
            {"comment": "region A", "mask_data_url": data_url(mask_bytes(box=(8, 8, 24, 24)))}])[0]
        second = self.service.add_annotations(artifact["id"], 1, [
            {"comment": "region B", "mask_data_url": data_url(mask_bytes(box=(40, 40, 56, 56)))}])[0]
        job = self.service.create_submission(
            artifact["id"], 1, [first["id"], second["id"]],
            execution_type="agent_task", assigned_agent_id="owner-A")
        self.service.claim_job(job["id"], "owner-A")
        edited = self._altered((8, 8, 23, 23))
        self.service.publish_candidate(job["id"], "owner-A", data_url(edited))
        self.assertEqual(self.repo.get_job(job["id"])["status"], "completed")

    def test_multi_annotation_publish_rejects_pixels_outside_union(self):
        artifact = self.asset()
        first = self.service.add_annotations(artifact["id"], 1, [
            {"comment": "region A", "mask_data_url": data_url(mask_bytes(box=(8, 8, 24, 24)))}])[0]
        second = self.service.add_annotations(artifact["id"], 1, [
            {"comment": "region B", "mask_data_url": data_url(mask_bytes(box=(40, 40, 56, 56)))}])[0]
        job = self.service.create_submission(
            artifact["id"], 1, [first["id"], second["id"]],
            execution_type="agent_task", assigned_agent_id="owner-A")
        self.service.claim_job(job["id"], "owner-A")
        outside = self._altered((30, 30, 38, 38))
        with self.assertRaises(InvalidGeneratedOutput):
            self.service.publish_candidate(job["id"], "owner-A", data_url(outside))

    def test_publish_rejects_cross_artifact_parent(self):
        _, _, job, _ = self._claimed_job()
        other = self.asset()
        foreign = self.repo.get_revision(other["accepted_revision_id"])
        with self.assertRaises(InvalidRequest):
            self.service.publish_candidate(
                job["id"], "owner-A", data_url(png_bytes()),
                parent_revision_id=foreign["id"])
        artifact_id = self.repo.get_job(job["id"])["artifact_id"]
        self.assertEqual(len(self.repo.list_revisions(artifact_id)), 1)

    def test_agent_publish_honours_branch_head_conflict(self):
        artifact = self.asset()
        branch = self.branch(artifact["accepted_revision_id"])
        annotation = self.service.add_annotations(artifact["id"], branch["number"], [
            {"comment": "agent task", "mask_data_url": data_url(mask_bytes())}])[0]
        job = self.service.create_submission(
            artifact["id"], branch["number"], [annotation["id"]],
            execution_type="agent_task", assigned_agent_id="agent-A")
        claimed = self.service.claim_job(job["id"], "agent-A")
        after_fork = self.branch(artifact["accepted_revision_id"], force=True,
                                 fork_owner="human-fork")
        self.service.publish_candidate(job["id"], "agent-A", data_url(png_bytes()))
        current = self.repo.get_artifact(artifact["id"])
        self.assertEqual(current["branch_head_revision_id"], after_fork["id"])
        completed = self.repo.get_job(job["id"])
        self.assertEqual(completed["error_code"], "branch_conflict")
        self.assertNotEqual(completed["final_candidate_revision_id"], after_fork["id"])
        self.assertEqual(claimed["status"], "processing")


if __name__ == "__main__":
    unittest.main()

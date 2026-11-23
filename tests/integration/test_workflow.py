"""Acceptance: mask preservation, reject/approve isolation, restart recovery."""
from __future__ import annotations

import io
import os
import unittest
from pathlib import Path

from PIL import Image

from emagr.api.app import build_service
from emagr.api.auth import Principal
from emagr.config import Config
from tests._helpers import ServiceTestCase, data_url, mask_bytes, png_bytes


class ReviewWorkflowTests(ServiceTestCase):
    def _job(self):
        artifact = self.asset()
        annotation = self.annotation(artifact)
        job = self.service.create_submission(artifact["id"], 1, [annotation["id"]])
        return artifact, annotation, self.service.claim_job(job["id"], "review-owner")

    def test_candidate_preserves_every_pixel_outside_mask(self):
        artifact, annotation, claimed = self._job()
        accepted_before = artifact["accepted_revision_id"]
        self.service.execute_job(claimed, "review-owner")
        candidate = self.repo.get_revision(
            [r for r in self.repo.list_revisions(artifact["id"]) if r["status"] == "candidate"][0]["id"])
        source, _ = self.repo.read_blob(self.repo.get_revision(accepted_before)["blob_id"])
        output, _ = self.repo.read_blob(candidate["blob_id"])
        from emagr.core.masks import verify_mask_preservation
        self.assertTrue(verify_mask_preservation(source, output, mask_bytes()))

    def test_reject_leaves_accepted_revision_unchanged(self):
        artifact, annotation, claimed = self._job()
        self.service.execute_job(claimed, "review-owner")
        candidate = next(r for r in self.repo.list_revisions(artifact["id"])
                         if r["status"] == "candidate")
        self.service.reject_candidate(candidate["id"], Principal("human"))
        self.assertEqual(self.repo.get_artifact(artifact["id"])["accepted_revision_id"],
                         artifact["accepted_revision_id"])
        self.assertEqual(self.repo.get_revision(candidate["id"])["status"], "rejected")

    def test_accept_updates_accepted_revision(self):
        artifact, annotation, claimed = self._job()
        self.service.execute_job(claimed, "review-owner")
        candidate = next(r for r in self.repo.list_revisions(artifact["id"])
                         if r["status"] == "candidate")
        self.service.accept_candidate(candidate["id"], Principal("human"))
        self.assertEqual(self.repo.get_artifact(artifact["id"])["accepted_revision_id"], candidate["id"])

    def test_restart_recovers_jobs_and_history(self):
        artifact, annotation, claimed = self._job()
        # Simulate an interrupted worker: claimed, no candidate committed.
        self.assertEqual(claimed["status"], "processing")
        second = build_service(self.cfg)
        recovered = second["service"].startup()
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["status"], "retry")
        self.assertEqual(len(second["service"].get_artifact(artifact["id"])["revisions"]), 1)
        self.assertEqual(len(second["service"].list_jobs()), 1)

    def test_metadata_never_returns_mask_binaries(self):
        artifact = self.asset()
        self.annotation(artifact)
        view = self.service.get_artifact(artifact["id"])
        rendered = str(view)
        self.assertNotIn("mask_data_url", rendered)
        self.assertNotIn("data:image", rendered)
        annotation = view["annotations"][0]
        self.assertTrue(annotation["mask_blob_id"])
        self.assertIn("geometry", annotation)


if __name__ == "__main__":
    unittest.main()

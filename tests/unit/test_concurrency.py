"""P0.3/P0.4 acceptance: transactions, single-writer, leases, recovery, idempotency."""
from __future__ import annotations

import unittest

from emagr.core.errors import JobConflict, RevisionConflict
from emagr.storage.repository import utc_now
from tests._helpers import ServiceTestCase


class ConcurrencyTests(ServiceTestCase):
    def _submission(self, annotation):
        return self.service.create_submission(annotation["artifact_id"], 1,
                                              [annotation["id"]], "idem-" + annotation["id"])

    def test_second_submission_on_same_revision_is_rejected(self):
        artifact = self.asset()
        annotation = self.annotation(artifact)
        first = self._submission(annotation)
        self.assertEqual(first["status"], "queued")
        with self.assertRaises(JobConflict) as error:
            self.service.create_submission(artifact["id"], 1, [annotation["id"]], "idem-2")
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(len(self.service.list_jobs()), 1)

    def test_idempotent_submission_returns_same_job(self):
        artifact = self.asset()
        annotation = self.annotation(artifact)
        a = self._submission(annotation)
        b = self.service.create_submission(artifact["id"], 1, [annotation["id"]],
                                           "idem-" + annotation["id"])
        self.assertEqual(a["id"], b["id"])

    def test_lease_claim_is_exclusive_and_renewable(self):
        artifact = self.asset()
        annotation = self.annotation(artifact)
        job = self._submission(annotation)
        first = self.repo.claim_job(job["id"], "owner-A", 600)
        self.assertEqual(first["status"], "processing")
        self.assertIsNone(self.repo.claim_job(job["id"], "owner-B", 600))
        self.assertTrue(self.repo.renew_lease(job["id"], "owner-A", 600))
        self.assertFalse(self.repo.renew_lease(job["id"], "owner-B", 600))
        self.assertTrue(self.repo.release_job(job["id"], "owner-A", first["fencing_token"]))
        self.assertEqual(self.repo.get_job(job["id"])["status"], "retry")

    def test_recovery_never_completes_on_uncheckpointed_revision(self):
        artifact = self.asset()
        annotation = self.annotation(artifact)
        job = self._submission(annotation)
        self.repo.claim_job(job["id"], "owner-A", 600)
        # A lone revision without a checkpoint is not evidence of completion.
        blob_id = self.repo.get_revision(artifact["accepted_revision_id"])["blob_id"]
        self.repo.add_revision(artifact_id=artifact["id"], blob_id=blob_id,
                               status="candidate", job_id=job["id"],
                               parent_revision_id=artifact["accepted_revision_id"])
        recovered = self.repo.recover_jobs()
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["status"], "retry")
        self.assertEqual(len(self.repo.checkpoints(job["id"])), 0)

    def test_recovery_without_output_retries_then_fails(self):
        artifact = self.asset()
        annotation = self.annotation(artifact)
        job = self._submission(annotation)
        self.repo.claim_job(job["id"], "owner-A", 1)
        recovered = self.repo.recover_jobs()
        self.assertEqual(recovered[0]["status"], "retry")
        for _ in range(3):
            self.repo.claim_job(job["id"], "owner-A", 1)
            self.repo.recover_jobs()
        final = self.repo.get_job(job["id"])
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["error_code"], "lease_expired")

    def test_restoring_earlier_revision_keeps_history(self):
        artifact = self.asset()
        original_id = artifact["accepted_revision_id"]
        blob_id = self.repo.get_revision(original_id)["blob_id"]
        candidate = self.repo.add_revision(artifact_id=artifact["id"], blob_id=blob_id,
                                           status="candidate")
        from emagr.api.auth import Principal
        self.service.accept_candidate(candidate["id"], Principal("human"))
        self.assertEqual(self.repo.get_artifact(artifact["id"])["accepted_revision_id"], candidate["id"])
        self.service.restore_revision(original_id, Principal("human"))
        revisions = self.repo.list_revisions(artifact["id"])
        self.assertEqual(len(revisions), 2)
        self.assertEqual(self.repo.get_artifact(artifact["id"])["accepted_revision_id"], original_id)


if __name__ == "__main__":
    unittest.main()

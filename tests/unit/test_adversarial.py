"""Adversarial regressions for the P0 defects found in review."""
from __future__ import annotations

import unittest
from dataclasses import replace

from emagr.api.auth import Principal
from emagr.api.events import EventBus
from emagr.core.errors import InvalidRequest, JobConflict, LeaseExpired, RevisionConflict
from emagr.jobs.coordinator import JobCoordinator
from tests._helpers import ServiceTestCase, data_url, mask_bytes


class RecoveryRegressionTests(ServiceTestCase):
    def _two_annotation_job(self):
        artifact = self.asset()
        first = self.annotation(artifact)
        second = self.service.add_annotations(artifact["id"], 1, [
            {"comment": "second region", "mask_data_url": data_url(mask_bytes())}])[0]
        job = self.service.create_submission(artifact["id"], 1, [first["id"], second["id"]])
        return artifact, [first, second], job

    def test_one_checkpoint_does_not_complete_a_two_annotation_batch(self):
        artifact, annotations, job = self._two_annotation_job()
        claimed = self.service.claim_job(job["id"], "owner-A")
        blob_id = self.repo.get_revision(artifact["accepted_revision_id"])["blob_id"]
        self.repo.commit_candidate(
            job["id"], "owner-A", claimed["fencing_token"], annotations[0]["id"], 0,
            blob_id=blob_id, provider_id="mock", model_id="simulated",
            prompt="first", parent_revision_id=artifact["accepted_revision_id"])
        recovered = self.repo.recover_jobs()
        self.assertEqual(recovered[0]["status"], "retry")
        self.assertEqual(len(self.repo.checkpoints(job["id"])), 1)
        self.assertEqual(len(self.repo.list_revisions(artifact["id"])), 2)

        self.repo.db.connect().execute(
            "UPDATE jobs SET status='processing', attempt=max_attempts, "
            "lease_owner='owner-A', lease_expires_at='2099-01-01T00:00:00+00:00' WHERE id=?",
            (job["id"],))
        recovered = self.repo.recover_jobs()
        self.assertEqual(recovered[0]["status"], "failed")
        self.assertEqual(recovered[0]["error_code"], "partial_batch")
        self.assertIn("1/2", recovered[0]["error_message"])

    def test_full_contiguous_checkpoint_sequence_completes(self):
        artifact, annotations, job = self._two_annotation_job()
        claimed = self.service.claim_job(job["id"], "owner-A")
        token = claimed["fencing_token"]
        blob_id = self.repo.get_revision(artifact["accepted_revision_id"])["blob_id"]
        parent = artifact["accepted_revision_id"]
        for position, annotation in enumerate(annotations):
            revision = self.repo.commit_candidate(
                job["id"], "owner-A", token, annotation["id"], position, blob_id=blob_id,
                provider_id="mock", model_id="simulated", prompt="edit",
                parent_revision_id=parent)
            parent = revision["id"]
        recovered = self.repo.recover_jobs()
        self.assertEqual(recovered[0]["status"], "completed")
        self.assertEqual(recovered[0]["final_candidate_revision_id"], parent)

    def test_resume_reuses_existing_checkpoint_without_duplicate_candidate(self):
        artifact, annotations, job = self._two_annotation_job()
        claimed = self.service.claim_job(job["id"], "owner-A")
        blob_id = self.repo.get_revision(artifact["accepted_revision_id"])["blob_id"]
        self.repo.commit_candidate(
            job["id"], "owner-A", claimed["fencing_token"], annotations[0]["id"], 0,
            blob_id=blob_id, provider_id="mock", model_id="simulated",
            prompt="first", parent_revision_id=artifact["accepted_revision_id"])
        self.repo.recover_jobs()
        reclaimed = self.service.claim_job(job["id"], "resume-owner")
        result = self.service.execute_job(reclaimed, "resume-owner")
        self.assertEqual(result["status"], "completed")
        revisions = self.repo.list_revisions(artifact["id"])
        self.assertEqual(len(revisions), 3)  # accepted + exactly two candidates


class FencingRegressionTests(ServiceTestCase):
    def _job(self):
        artifact = self.asset()
        annotation = self.annotation(artifact)
        job = self.service.create_submission(artifact["id"], 1, [annotation["id"]])
        return artifact, job

    def test_wrong_owner_creates_zero_candidates(self):
        artifact, job = self._job()
        claimed = self.service.claim_job(job["id"], "owner-A")
        before = len(self.repo.list_revisions(artifact["id"]))
        with self.assertRaises(LeaseExpired):
            self.service.execute_job(claimed, "owner-B")
        self.assertEqual(len(self.repo.list_revisions(artifact["id"])), before)
        self.assertEqual(self.repo.get_job(job["id"])["status"], "processing")

    def test_stale_fencing_token_creates_zero_candidates(self):
        artifact, job = self._job()
        stale = self.service.claim_job(job["id"], "owner-A")
        self.repo.release_job(job["id"], "owner-A", stale["fencing_token"])
        self.service.claim_job(job["id"], "owner-B")
        before = len(self.repo.list_revisions(artifact["id"]))
        with self.assertRaises(LeaseExpired):
            self.service.execute_job(stale, "owner-A")
        self.assertEqual(len(self.repo.list_revisions(artifact["id"])), before)

    def test_expired_lease_cannot_commit(self):
        artifact, job = self._job()
        claimed = self.service.claim_job(job["id"], "owner-A")
        past = "2000-01-01T00:00:00+00:00"
        self.repo.db.connect().execute(
            "UPDATE jobs SET lease_expires_at=? WHERE id=?", (past, job["id"]))
        before = len(self.repo.list_revisions(artifact["id"]))
        with self.assertRaises(LeaseExpired):
            self.repo.commit_candidate(
                job["id"], "owner-A", claimed["fencing_token"], "a" * 32, 0,
                blob_id=self.repo.get_revision(artifact["accepted_revision_id"])["blob_id"],
                provider_id="mock", model_id="simulated", prompt="x",
                parent_revision_id=artifact["accepted_revision_id"])
        self.assertEqual(len(self.repo.list_revisions(artifact["id"])), before)


class RevisionImmutabilityTests(ServiceTestCase):
    def test_accept_and_restore_are_atomic_and_do_not_rewrite_history(self):
        artifact = self.asset()
        original_id = artifact["accepted_revision_id"]
        blob_id = self.repo.get_revision(original_id)["blob_id"]
        candidate = self.repo.add_revision(artifact_id=artifact["id"], blob_id=blob_id,
                                           status="candidate")
        self.service.accept_candidate(candidate["id"], Principal("human"))
        self.assertEqual(self.repo.get_artifact(artifact["id"])["accepted_revision_id"], candidate["id"])
        self.assertEqual(self.repo.get_revision(original_id)["status"], "accepted")
        with self.assertRaises(InvalidRequest):
            self.repo.set_revision_status(original_id, "candidate")
        self.service.restore_revision(original_id, Principal("human"))
        self.assertEqual(self.repo.get_artifact(artifact["id"])["accepted_revision_id"], original_id)
        self.assertEqual(self.repo.get_revision(candidate["id"])["status"], "accepted")
        self.assertEqual(len(self.repo.list_revisions(artifact["id"])), 2)


class CoordinatorRegressionTests(ServiceTestCase):
    def test_worker_never_claims_agent_task(self):
        artifact = self.asset()
        annotation = self.annotation(artifact)
        task = self.service.create_submission(artifact["id"], 1, [annotation["id"]],
                                              execution_type="agent_task",
                                              assigned_agent_id="external-agent")
        coordinator = JobCoordinator(self.service, self.cfg)
        self.assertIsNone(coordinator.claim_next("worker"))
        other = self.asset()
        other_annotation = self.annotation(other)
        provider_job = self.service.create_submission(other["id"], 1, [other_annotation["id"]])
        self.assertEqual(coordinator.claim_next("worker")["id"], provider_job["id"])


class EventContinuityTests(ServiceTestCase):
    def test_replay_returns_exact_gap_and_signals_unreplayable_gap(self):
        self.repo.event_history_limit = 50
        bus = EventBus(self.repo, replace(self.cfg, event_history_limit=50))
        for i in range(100):
            event = self.repo.emit_event("job.progress", payload={"i": i})
            bus.publish(event)
        tail = bus.replay(after=90)
        self.assertEqual([e["data"]["i"] for e in tail], list(range(90, 100)))
        gap = bus.replay(after=10)
        self.assertEqual(gap[0]["type"], "resync")

    def test_overflow_marker_is_always_delivered(self):
        bus = EventBus(self.repo, replace(self.cfg, sse_queue_size=2))
        subscriber = bus.subscribe(0, "overflow-test")
        self.addCleanup(bus.unsubscribe, "overflow-test")
        for i in range(25):
            bus.publish(self.repo.emit_event("job.progress", payload={"i": i}))
        frames = bus.frames(subscriber, timeout=0.05)
        seen = ""
        for frame in frames:
            seen += frame
            if "event: resync" in seen:
                break
        self.assertIn("event: resync", seen)
        self.assertIn("id: ", seen)


class BranchConcurrencyTests(ServiceTestCase):
    def _in_flight_branch_job(self):
        artifact = self.asset()
        branch = self.branch(artifact["accepted_revision_id"])
        annotation = self.service.add_annotations(artifact["id"], branch["number"], [
            {"comment": "branch edit", "mask_data_url": data_url(mask_bytes())}])[0]
        job = self.service.create_submission(artifact["id"], branch["number"],
                                             [annotation["id"]])
        claimed = self.service.claim_job(job["id"], "branch-owner")
        self.assertEqual(claimed["status"], "processing")
        return artifact, branch, claimed

    def test_active_job_blocks_head_replacement(self):
        artifact, branch, _ = self._in_flight_branch_job()
        before = self.repo.get_artifact(artifact["id"])
        count_before = len(self.repo.list_revisions(artifact["id"]))
        with self.assertRaises(JobConflict):
            self.branch(artifact["accepted_revision_id"])
        after = self.repo.get_artifact(artifact["id"])
        self.assertEqual(after["branch_head_revision_id"], before["branch_head_revision_id"])
        self.assertEqual(len(self.repo.list_revisions(artifact["id"])), count_before)

    def test_explicit_fork_wins_and_in_flight_job_reports_conflict(self):
        artifact, branch, claimed = self._in_flight_branch_job()
        fork = self.branch(
            artifact["accepted_revision_id"], force=True, fork_owner="human-fork")
        self.assertEqual(self.repo.get_artifact(artifact["id"])["branch_head_revision_id"],
                         fork["id"])

        result = self.service.execute_job(claimed, "branch-owner")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["error_code"], "branch_conflict")
        candidate = result["final_candidate_revision_id"]
        self.assertTrue(candidate)
        self.assertNotEqual(candidate, fork["id"])

        after = self.repo.get_artifact(artifact["id"])
        self.assertEqual(after["branch_head_revision_id"], fork["id"])
        self.assertEqual(after["accepted_revision_id"], artifact["accepted_revision_id"])
        self.assertEqual(self.repo.get_revision(fork["id"])["status"], "candidate")
        self.assertEqual(self.repo.get_revision(candidate)["status"], "candidate")

    def test_cas_expected_head_rejects_stale_branch_request(self):
        artifact = self.asset()
        branch = self.branch(artifact["accepted_revision_id"])
        other = self.branch(branch["id"])
        count_before = len(self.repo.list_revisions(artifact["id"]))
        events_before = len(self.repo.list_events())
        with self.assertRaises(RevisionConflict):
            self.branch(
                artifact["accepted_revision_id"], expected_head=branch["id"])
        self.assertEqual(len(self.repo.list_revisions(artifact["id"])), count_before)
        self.assertEqual(len(self.repo.list_events()), events_before)
        self.assertEqual(self.repo.get_artifact(artifact["id"])["branch_head_revision_id"],
                         other["id"])


if __name__ == "__main__":
    unittest.main()

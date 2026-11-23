"""Application services: orchestration, no HTTP concerns, no global lock across I/O."""
from __future__ import annotations

import base64
import re
import threading
import uuid
from typing import Any

from ..core import masks as mask_ops
from ..core import validation
from ..core.errors import (InvalidRequest, InvalidGeneratedOutput, JobConflict, NotFound,
                           RevisionConflict, AuthorizationError, LeaseExpired)
from ..core.masks import geometry_from_mask_png
from ..core.validation import DecodedImage, decode_image, decode_mask, from_bytes, parse_data_url
from ..storage.repository import Repository
from .events import EventBus


class EmagrService:
    def __init__(self, cfg, repo: Repository, provider, bus: EventBus):
        self.cfg = cfg
        self.repo = repo
        self.provider = provider
        self.bus = bus

    # ---------------------------------------------------------------- events
    def _emit(self, event_type: str, **kwargs) -> dict:
        event = self.repo.emit_event(event_type, **kwargs)
        self.bus.publish(event)
        return event

    def startup(self) -> list[dict]:
        recovered = self.repo.recover_jobs()
        for job in recovered:
            self._emit("job.completed" if job["status"] == "completed" else
                       "job.failed" if job["status"] == "failed" else "job.queued",
                       artifact_id=job["artifact_id"], job_id=job["id"],
                       payload={"status": job["status"], "recovered": True})
        return recovered

    # -------------------------------------------------------------- views
    def _view_revision(self, revision: dict) -> dict:
        result = dict(revision)
        result["url"] = (f"/v1/artifacts/{revision['artifact_id']}"
                         f"/revisions/{revision['number']}")
        return result

    def _view_artifact(self, artifact: dict) -> dict:
        result = dict(artifact)
        revisions = self.repo.list_revisions(artifact["id"])
        result["revisions"] = [self._view_revision(r) for r in revisions]
        result["revision"] = revisions[-1]["number"] if revisions else 0
        accepted = artifact.get("accepted_revision_id")
        result["accepted_revision_id"] = accepted
        result["annotations"] = self.repo.list_annotations(artifact["id"])
        result["url"] = (f"/v1/artifacts/{artifact['id']}/revisions/"
                         f"{next((r['number'] for r in revisions if r['id'] == accepted), revisions[-1]['number'] if revisions else 1)}")
        return result

    # ------------------------------------------------------------ artifacts
    def import_image(self, data_url: Any, prompt: str = "", *, owner: str = "human") -> dict:
        decoded = decode_image(data_url, self.cfg, purpose="imported image")
        artifact_id = uuid.uuid4().hex
        artifact = self.repo.create_artifact_with_revision(artifact_id, prompt, "import", decoded, owner)
        self._emit("artifact.created", artifact_id=artifact_id,
                   payload={"operation": "import"})
        self._emit("revision.accepted", artifact_id=artifact_id,
                   revision_id=artifact["accepted_revision_id"])
        return self._view_artifact(artifact)

    def generate_image(self, prompt: str, size: str = "1024x1024", *, owner: str = "human") -> dict:
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 10000:
            raise InvalidRequest("valid prompt required")
        caps = self.provider.capabilities
        if not caps.supports_generation:
            raise InvalidRequest(f"{caps.provider_id} does not support generation")
        # External I/O: no lock, no transaction held.
        output = self.provider.generate(prompt.strip(), size)
        decoded = _decoded_output(output, self.cfg)
        artifact_id = uuid.uuid4().hex
        artifact = self.repo.create_artifact_with_revision(
            artifact_id, prompt.strip(), "generate", decoded, owner,
            provider_id=caps.provider_id, model_id=caps.model_id)
        self._emit("artifact.created", artifact_id=artifact_id,
                   payload={"operation": "generate", "provider_id": caps.provider_id,
                            "model_id": caps.model_id})
        self._emit("revision.accepted", artifact_id=artifact_id,
                   revision_id=artifact["accepted_revision_id"])
        return self._view_artifact(artifact)

    def list_artifacts(self, limit: int = 100) -> list[dict]:
        return [self._view_artifact(a) for a in self.repo.list_artifacts(limit)]

    def get_artifact(self, artifact_id: str) -> dict:
        return self._view_artifact(self.repo.get_artifact(artifact_id))

    def revision_bytes(self, artifact_id: str, number: int) -> tuple[bytes, str]:
        revision = self.repo.get_revision_by_number(artifact_id, number)
        return self.repo.read_blob(revision["blob_id"])

    def list_revisions(self, artifact_id: str) -> list[dict]:
        self.repo.get_artifact(artifact_id)
        return [self._view_revision(r) for r in self.repo.list_revisions(artifact_id)]

    # ---------------------------------------------------------- annotations
    def add_annotations(self, artifact_id: str, revision_number: int,
                        entries: list[dict]) -> list[dict]:
        artifact = self.repo.get_artifact(artifact_id)
        revision = self.repo.get_revision_by_number(artifact_id, revision_number)
        if revision["id"] not in (artifact.get("accepted_revision_id"),
                                  artifact.get("branch_head_revision_id")):
            raise RevisionConflict(
                "annotations must target the accepted revision or the active branch head")
        if not isinstance(entries, list) or not 1 <= len(entries) <= self.cfg.max_annotations:
            raise InvalidRequest(f"1-{self.cfg.max_annotations} annotations required")
        rows = []
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("comment"), str) or \
                    not entry["comment"].strip() or len(entry["comment"]) > 4000:
                raise InvalidRequest("annotation comment required (max 4000 chars)")
            mask_blob_id = None
            geometry: dict = {}
            if entry.get("mask_data_url") is not None:
                decoded_mask = decode_mask(entry["mask_data_url"], self.cfg,
                                           (revision["width"], revision["height"]))
                mask_blob_id = self.repo.put_blob(decoded_mask, kind="mask")
                geometry = geometry_from_mask_png(decoded_mask.raw).as_dict()
            rows.append({
                "artifact_id": artifact_id,
                "revision_id": revision["id"],
                "comment": entry["comment"].strip(),
                "kind": entry.get("kind", "region"),
                "mask_blob_id": mask_blob_id,
                "geometry": geometry,
            })
        created = self.repo.add_annotations(rows)
        for row in created:
            self._emit("annotation.created", artifact_id=artifact_id,
                       revision_id=revision["id"], payload={"annotation_id": row["id"]})
        return created

    def get_annotations(self, artifact_id: str, revision_number: int | None = None) -> dict:
        self.repo.get_artifact(artifact_id)
        revision_id = None
        if revision_number is not None:
            revision_id = self.repo.get_revision_by_number(artifact_id, revision_number)["id"]
        return {"annotations": self.repo.list_annotations(artifact_id, revision_id),
                "revision": revision_number}

    def update_annotation(self, annotation_id: str, *, comment: str | None = None) -> dict:
        existing = self.repo.annotations_by_ids([annotation_id]).get(annotation_id)
        if existing is None:
            raise NotFound("annotation not found")
        result = self.repo.update_annotation(annotation_id, comment=comment)
        self._emit("annotation.updated", artifact_id=result["artifact_id"],
                   revision_id=result["revision_id"],
                   payload={"annotation_id": annotation_id})
        return result

    def delete_annotation(self, annotation_id: str) -> dict:
        result = self.repo.delete_annotation(annotation_id)
        self._emit("annotation.updated", artifact_id=result["artifact_id"],
                   revision_id=result["revision_id"],
                   payload={"annotation_id": annotation_id, "deleted": True})
        return result

    def branch_revision(self, revision_id: str, *, force: bool = False,
                        fork_owner: str | None = None,
                        expected_head: str | None = None) -> dict:
        if not isinstance(expected_head, str) or not re.fullmatch(r"[a-f0-9]{32}", expected_head):
            raise InvalidRequest("expected_head is required for branch creation")
        source = self.repo.get_revision(revision_id)
        revision = self.repo.create_branch_atomic(
            revision_id, expected_head=expected_head, force=force, fork_owner=fork_owner)
        self._emit("revision.candidate", artifact_id=source["artifact_id"],
                   revision_id=revision["id"],
                   payload={"branched_from": revision_id, "parent_revision_id": source["id"],
                            "branch_head": True, "fork_owner": fork_owner})
        return self._view_revision(revision)

    # ------------------------------------------------------------------ jobs
    def create_submission(self, artifact_id: str, revision_number: int,
                          annotation_ids: list[str], idempotency_key: str | None = None,
                          *, execution_type: str = "provider_edit",
                          assigned_agent_id: str | None = None) -> dict:
        artifact = self.repo.get_artifact(artifact_id)
        revision = self.repo.get_revision_by_number(artifact_id, revision_number)
        editable = revision["id"] in (artifact.get("accepted_revision_id"),
                                      artifact.get("branch_head_revision_id"))
        if not editable:
            raise RevisionConflict(
                "submission must target the accepted revision or the active branch head")
        if not isinstance(annotation_ids, list) or \
                not 1 <= len(annotation_ids) <= self.cfg.max_annotations or \
                len(set(annotation_ids)) != len(annotation_ids):
            raise InvalidRequest("1-20 distinct annotation IDs required")
        key = idempotency_key or uuid.uuid4().hex
        job = self.repo.create_job(
            artifact_id=artifact_id, base_revision_id=revision["id"],
            annotation_ids=annotation_ids, execution_type=execution_type,
            assigned_agent_id=assigned_agent_id, idempotency_key=key,
            max_attempts=self.cfg.max_attempts)
        if job["created_at"] == job["updated_at"]:
            self._emit("job.queued", artifact_id=artifact_id, job_id=job["id"],
                       payload={"execution_type": execution_type,
                                "annotation_ids": annotation_ids})
        return job

    def claim_job(self, job_id: str, owner: str) -> dict:
        job = self.repo.claim_job(job_id, owner, self.cfg.lease_seconds)
        if job is None:
            raise JobConflict("job could not be claimed")
        self._emit("job.claimed", artifact_id=job["artifact_id"], job_id=job_id,
                   payload={"owner": owner, "attempt": job["attempt"]})
        return job

    def renew_job(self, job_id: str, owner: str) -> dict:
        if not self.repo.renew_lease(job_id, owner, self.cfg.lease_seconds):
            raise JobConflict("lease is not held or has expired")
        return self.repo.get_job(job_id)

    def release_job(self, job_id: str, owner: str, fencing_token: int | None = None) -> dict:
        token = fencing_token if fencing_token is not None else int(
            self.repo.get_job(job_id).get("fencing_token") or 0)
        if not self.repo.release_job(job_id, owner, token):
            raise JobConflict("lease is not held")
        self._emit("job.queued", job_id=job_id, payload={"released": True})
        return self.repo.get_job(job_id)

    def cancel_job(self, job_id: str) -> dict:
        job = self.repo.request_cancel(job_id)
        self._emit("job.cancelled", artifact_id=job["artifact_id"], job_id=job_id)
        return job

    def list_jobs(self, limit: int = 100) -> list[dict]:
        return self.repo.list_jobs(limit)

    def get_job(self, job_id: str) -> dict:
        return self.repo.get_job(job_id)

    def job_events(self, job_id: str) -> list[dict]:
        self.repo.get_job(job_id)
        return self.repo.list_events(job_id=job_id, limit=1000)

    # -------------------------------------------------------------- editing
    def _keep_lease_alive(self, job_id: str, owner: str, token: int, stop: threading.Event):
        interval = max(1.0, self.cfg.lease_seconds / 3)
        while not stop.wait(interval):
            try:
                if not self.repo.renew_lease(job_id, owner, self.cfg.lease_seconds, token):
                    return
            except Exception:
                return

    def execute_job(self, job: dict, owner: str) -> dict:
        """Run provider I/O outside locks; fence every commit with the lease token."""
        job_id = job["id"]
        token = int(job.get("fencing_token") or 0)
        if not self.repo.verify_lease(job_id, owner, token):
            raise LeaseExpired("job is not held by this owner with a valid lease")
        if job.get("execution_type") != "provider_edit":
            raise InvalidRequest("this worker executes provider_edit jobs only")

        stop = threading.Event()
        keeper = threading.Thread(target=self._keep_lease_alive, args=(job_id, owner, token, stop),
                                  daemon=True, name=f"lease-{job_id[:8]}")
        keeper.start()
        try:
            self._emit("job.started", artifact_id=job["artifact_id"], job_id=job_id)
            expected = job["annotation_ids"]
            checkpoints = {c["annotation_id"]: c for c in self.repo.checkpoints(job_id)}
            annotations = self.repo.annotations_by_ids(expected)
            if len(annotations) != len(expected):
                raise InvalidRequest("one or more annotations were deleted before processing")
            parent_id = job["base_revision_id"]
            for annotation_id in expected:
                if annotation_id not in checkpoints:
                    break
                parent_id = checkpoints[annotation_id]["revision_id"]

            for index, annotation_id in enumerate(expected):
                if annotation_id in checkpoints:
                    parent_id = checkpoints[annotation_id]["revision_id"]
                    continue
                annotation = annotations[annotation_id]
                parent = self.repo.get_revision(parent_id)
                source_raw, mime = self.repo.read_blob(parent["blob_id"])
                if not annotation.get("mask_blob_id"):
                    raise InvalidRequest("annotation has no selection mask")
                mask_raw, _ = self.repo.read_blob(annotation["mask_blob_id"])
                image_url = f"data:{mime};base64,{base64.b64encode(source_raw).decode()}"
                mask_url = "data:image/png;base64," + base64.b64encode(mask_raw).decode()
                width, height = parent["width"], parent["height"]
                size = f"{min(1920, max(256, width))}x{min(1920, max(256, height))}"
                output = self.provider.edit(
                    annotation["comment"], size, image_data_url=image_url,
                    mask_data_url=mask_url, geometry=annotation.get("geometry", {}))
                candidate = _decoded_output(output, self.cfg)
                if not mask_ops.verify_mask_preservation(source_raw, candidate.raw, mask_raw):
                    raise InvalidGeneratedOutput("generated output altered pixels outside the mask")
                blob_id = self.repo.put_blob(candidate, kind="image")
                caps = self.provider.capabilities
                revision = self.repo.commit_candidate(
                    job_id, owner, token, annotation_id, index, blob_id=blob_id,
                    provider_id=caps.provider_id, model_id=caps.model_id,
                    prompt=annotation["comment"], parent_revision_id=parent_id)
                parent_id = revision["id"]
                self._emit("revision.candidate", artifact_id=job["artifact_id"],
                           job_id=job_id, revision_id=revision["id"],
                           payload={"index": index, "total": len(expected),
                                    "provider_id": caps.provider_id, "model_id": caps.model_id})
                self._emit("job.progress", artifact_id=job["artifact_id"], job_id=job_id,
                           payload={"stage": "saving", "completed": index + 1, "total": len(expected)})
            completed = self.repo.complete_job(job_id, owner, parent_id, token)
            if completed.get("error_code") == "branch_conflict":
                self._emit("job.conflicted", artifact_id=job["artifact_id"], job_id=job_id,
                           payload={"code": "branch_conflict",
                                    "candidate_revision_id": completed.get("final_candidate_revision_id")})
            else:
                self._emit("job.completed", artifact_id=job["artifact_id"], job_id=job_id,
                           payload={"candidate_count": len(expected)})
            return completed
        except Exception as exc:
            code = getattr(exc, "code", "provider_unavailable")
            if not isinstance(getattr(exc, "status", None), int):
                code = "internal_error"
            try:
                failed = self.repo.fail_job(job_id, owner, code, str(exc), token)
                self._emit("job.failed", artifact_id=job["artifact_id"], job_id=job_id,
                           payload={"error_code": code, "status": failed["status"]})
            except LeaseExpired:
                self._emit("job.failed", artifact_id=job["artifact_id"], job_id=job_id,
                           payload={"error_code": "lease_expired", "status": "unchanged"})
            raise
        finally:
            stop.set()

    def publish_candidate(self, job_id: str, owner: str, data_url: Any,
                          parent_revision_id: str | None = None, prompt: str = "") -> dict:
        """Agent-task workflow: an assigned agent returns a finished candidate."""
        job = self.repo.get_job(job_id)
        token = int(job.get("fencing_token") or 0)
        if not self.repo.verify_lease(job_id, owner, token):
            raise LeaseExpired("job is not held by this agent with a valid lease")
        if job["execution_type"] != "agent_task":
            raise InvalidRequest("job is not an agent_task")
        if job.get("assigned_agent_id") and job["assigned_agent_id"] != owner:
            raise AuthorizationError("job is assigned to a different agent")
        decoded = _decoded_output(data_url, self.cfg)
        parent = (self.repo.get_revision(parent_revision_id) if parent_revision_id
                  else self.repo.get_revision(job["base_revision_id"]))
        if parent["artifact_id"] != job["artifact_id"]:
            raise InvalidRequest("parent revision belongs to another artifact")
        if parent["id"] not in (job["base_revision_id"],
                                 self.repo.get_artifact(job["artifact_id"]).get("branch_head_revision_id")):
            raise RevisionConflict("parent revision is not a permitted lineage head")
        source_raw, _ = self.repo.read_blob(parent["blob_id"])
        annotations = self.repo.annotations_by_ids(job["annotation_ids"])
        if len(annotations) != len(job["annotation_ids"]):
            raise InvalidRequest("one or more annotations were deleted before publication")
        permitted = []
        for annotation in annotations.values():
            if annotation["revision_id"] != job["base_revision_id"] or \
                    not annotation.get("mask_blob_id"):
                raise InvalidRequest("annotation does not belong to this task's source revision")
            permitted.append(self.repo.read_blob(annotation["mask_blob_id"])[0])
        combined = mask_ops.union_masks(permitted)
        if not mask_ops.verify_mask_preservation(source_raw, decoded.raw, combined):
            raise InvalidGeneratedOutput("published output altered pixels outside the selected regions")
        blob_id = self.repo.put_blob(decoded, kind="image")
        revision = self.repo.complete_agent_candidate(
            job_id, owner, token, blob_id=blob_id, parent_revision_id=parent["id"],
            prompt=prompt, provider_id="agent:" + owner, model_id="agent-published")
        completed = self.repo.get_job(job_id)
        payload = {"agent": owner}
        if completed.get("error_code") == "branch_conflict":
            payload["branch_conflict"] = True
        self._emit("revision.candidate", artifact_id=job["artifact_id"], job_id=job_id,
                   revision_id=revision["id"], payload=payload)
        if completed.get("error_code") == "branch_conflict":
            self._emit("job.conflicted", artifact_id=job["artifact_id"], job_id=job_id,
                       payload={"code": "branch_conflict",
                                "candidate_revision_id": revision["id"]})
        return self.get_job(job_id)

    # ------------------------------------------------------------ review
    def accept_candidate(self, revision_id: str, principal) -> dict:
        if not principal.allows("human"):
            raise AuthorizationError("only the human owner may accept revisions")
        revision = self.repo.get_revision(revision_id)
        result = self.repo.accept_revision_atomic(
            revision_id, clear_head=revision.get("artifact_id") is not None)
        self._emit("revision.accepted", artifact_id=revision["artifact_id"],
                   revision_id=revision_id)
        self._emit("artifact.updated", artifact_id=revision["artifact_id"])
        return self._view_revision(result)

    def reject_candidate(self, revision_id: str, principal) -> dict:
        if not principal.allows("human"):
            raise AuthorizationError("only the human owner may reject revisions")
        revision = self.repo.get_revision(revision_id)
        result = self.repo.reject_revision_atomic(revision_id)
        self._emit("revision.rejected", artifact_id=revision["artifact_id"],
                   revision_id=revision_id)
        return self._view_revision(result)

    def restore_revision(self, revision_id: str, principal) -> dict:
        if not principal.allows("human"):
            raise AuthorizationError("only the human owner may restore revisions")
        target = self.repo.get_revision(revision_id)
        result = self.repo.accept_revision_atomic(revision_id, clear_head=True)
        self._emit("revision.accepted", artifact_id=target["artifact_id"],
                   revision_id=revision_id, payload={"restored": True})
        return self._view_revision(result)

    def compare_revisions(self, left_id: str, right_id: str) -> dict:
        left, right = self.repo.get_revision(left_id), self.repo.get_revision(right_id)
        return {"left": self._view_revision(left), "right": self._view_revision(right),
                "same_blob": left["blob_id"] == right["blob_id"]}

    # ------------------------------------------------------------ providers
    def providers(self) -> list[dict]:
        caps = self.provider.capabilities
        return [{**caps.as_dict(), "configured": bool(getattr(self.provider, "configured", True))}]


def _decoded_output(data_url: Any, cfg) -> DecodedImage:
    if not isinstance(data_url, str):
        raise InvalidGeneratedOutput("provider returned a non-string image")
    mime, raw = parse_data_url(data_url)
    return from_bytes(raw, mime, cfg, purpose="provider output")

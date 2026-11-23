"""Data access with all concurrency-sensitive transitions done in SQLite transactions."""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from ..core.errors import (AuthorizationError, InvalidRequest, JobConflict,
                           LeaseExpired, NotFound, RevisionConflict)
from ..core.validation import DecodedImage
from .blobs import BlobStore
from .database import Database


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _plus(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def _dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


def _json(value: Any, default: Any) -> Any:
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, type(default)) else default
    except (ValueError, TypeError):
        return default


class Repository:
    def __init__(self, db: Database, blobs: BlobStore, event_history_limit: int = 2000):
        self.db = db
        self.blobs = blobs
        self.event_history_limit = event_history_limit

    # ---------------------------------------------------------------- blobs
    def put_blob(self, decoded: DecodedImage, *, kind: str) -> str:
        blob_id = self.blobs.put(decoded, kind=kind)
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO blobs(id,kind,mime,width,height,byte_size,sha256,path,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (blob_id, kind, decoded.mime, decoded.width, decoded.height,
                 len(decoded.raw), decoded.sha256, kind, utc_now()))
        return blob_id

    def blob(self, blob_id: str) -> dict:
        row = self.db.connect().execute("SELECT * FROM blobs WHERE id=?", (blob_id,)).fetchone()
        if row is None:
            raise NotFound("blob not found")
        return dict(row)

    def read_blob(self, blob_id: str) -> tuple[bytes, str]:
        row = self.blob(blob_id)
        ext = _EXT_FOR_MIME(row["mime"])
        return self.blobs.read(blob_id, kind=row["kind"], ext=ext), row["mime"]

    # ------------------------------------------------------------ artifacts
    def create_artifact(self, artifact_id: str, prompt: str, operation: str,
                        owner: str = "human", *, conn=None) -> dict:
        now = utc_now()
        with self.db.transaction() as tx:
            tx.execute(
                "INSERT INTO artifacts(id,owner,prompt,operation,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (artifact_id, owner, prompt, operation, now, now))
        return self.get_artifact(artifact_id)

    def create_artifact_with_revision(self, artifact_id: str, prompt: str, operation: str,
                                      decoded, owner: str = "human",
                                      status: str = "accepted",
                                      provider_id: str | None = None,
                                      model_id: str | None = None) -> dict:
        """Artifact + its first revision commit atomically."""
        blob_id = self.put_blob(decoded, kind="image")
        with self.db.transaction() as conn:
            now = utc_now()
            conn.execute(
                "INSERT INTO artifacts(id,owner,prompt,operation,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (artifact_id, owner, prompt, operation, now, now))
            revision_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO revisions(id,artifact_id,parent_revision_id,job_id,provider_id,model_id,"
                "prompt,source_annotation_ids,blob_id,status,number,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (revision_id, artifact_id, None, None, provider_id, model_id, prompt, "[]",
                 blob_id, status, 1, now))
            if status == "accepted":
                conn.execute("UPDATE artifacts SET accepted_revision_id=?,updated_at=? WHERE id=?",
                             (revision_id, now, artifact_id))
        return self.get_artifact(artifact_id)

    def get_artifact(self, artifact_id: str) -> dict:
        row = self.db.connect().execute("SELECT * FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
        if row is None:
            raise NotFound("artifact not found")
        return dict(row)

    def list_artifacts(self, limit: int = 100) -> list[dict]:
        rows = self.db.connect().execute(
            "SELECT * FROM artifacts ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def set_accepted_revision(self, artifact_id: str, revision_id: str) -> None:
        with self.db.transaction() as conn:
            conn.execute("UPDATE artifacts SET accepted_revision_id=?, updated_at=? WHERE id=?",
                         (revision_id, utc_now(), artifact_id))

    # ------------------------------------------------------------ revisions
    def add_revision(self, *, artifact_id: str, blob_id: str, status: str,
                     parent_revision_id: str | None = None, job_id: str | None = None,
                     provider_id: str | None = None, model_id: str | None = None,
                     prompt: str = "", annotation_ids: list[str] | None = None,
                     number: int | None = None, conn=None) -> dict:
        revision_id = uuid.uuid4().hex
        tx_ctx = self.db.transaction() if conn is None else _nullcontext(conn)
        with tx_ctx as tx:
            if number is None:
                number = tx.execute(
                    "SELECT COALESCE(MAX(number),0)+1 FROM revisions WHERE artifact_id=?",
                    (artifact_id,)).fetchone()[0]
            tx.execute(
                "INSERT INTO revisions(id,artifact_id,parent_revision_id,job_id,provider_id,model_id,"
                "prompt,source_annotation_ids,blob_id,status,number,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (revision_id, artifact_id, parent_revision_id, job_id, provider_id, model_id,
                 prompt, json.dumps(annotation_ids or []), blob_id, status, number, utc_now()))
            if status == "accepted":
                tx.execute("UPDATE artifacts SET accepted_revision_id=?, updated_at=? WHERE id=?",
                           (revision_id, utc_now(), artifact_id))
        return self.get_revision(revision_id)

    def get_revision(self, revision_id: str) -> dict:
        row = self.db.connect().execute("SELECT * FROM revisions WHERE id=?", (revision_id,)).fetchone()
        if row is None:
            raise NotFound("revision not found")
        return self._present_revision(dict(row))

    def _present_revision(self, row: dict) -> dict:
        result = dict(row)
        result["source_annotation_ids"] = _json(result.get("source_annotation_ids"), [])
        blob = self.blob(result["blob_id"])
        result["mime"] = blob["mime"]
        result["width"] = blob["width"]
        result["height"] = blob["height"]
        result["sha256"] = blob["sha256"]
        result["size_bytes"] = blob["byte_size"]
        return result

    def list_revisions(self, artifact_id: str) -> list[dict]:
        rows = self.db.connect().execute(
            "SELECT * FROM revisions WHERE artifact_id=? ORDER BY number", (artifact_id,)).fetchall()
        return [self._present_revision(dict(r)) for r in rows]

    def get_revision_by_number(self, artifact_id: str, number: int) -> dict:
        row = self.db.connect().execute(
            "SELECT * FROM revisions WHERE artifact_id=? AND number=?", (artifact_id, number)).fetchone()
        if row is None:
            raise NotFound("revision not found")
        return self._present_revision(dict(row))

    def accepted_revision(self, artifact_id: str) -> dict:
        artifact = self.get_artifact(artifact_id)
        if not artifact.get("accepted_revision_id"):
            raise NotFound("artifact has no accepted revision")
        return self.get_revision(artifact["accepted_revision_id"])

    def set_revision_status(self, revision_id: str, target: str) -> dict:
        from ..core.revisions import check_transition
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM revisions WHERE id=?", (revision_id,)).fetchone()
            if row is None:
                raise NotFound("revision not found")
            check_transition(row["status"], target)
            conn.execute("UPDATE revisions SET status=? WHERE id=?", (target, revision_id))
            if target == "accepted":
                conn.execute("UPDATE artifacts SET accepted_revision_id=?,updated_at=? WHERE id=?",
                             (revision_id, utc_now(), row["artifact_id"]))
        return self.get_revision(revision_id)

    def has_active_job(self, artifact_id: str) -> bool:
        with self.db.transaction() as conn:
            return bool(conn.execute(
                "SELECT 1 FROM jobs WHERE artifact_id=? AND "
                "status IN ('queued','reserved','processing','retry') LIMIT 1",
                (artifact_id,)).fetchone())

    def create_branch_atomic(self, source_revision_id: str, *, expected_head: str,
                             force: bool, fork_owner: str | None) -> dict:
        """Insert the candidate and CAS the head in one transaction; no orphans."""
        with self.db.transaction() as conn:
            source = conn.execute("SELECT * FROM revisions WHERE id=?",
                                  (source_revision_id,)).fetchone()
            if source is None:
                raise NotFound("revision not found")
            artifact = conn.execute(
                "SELECT branch_head_revision_id, accepted_revision_id FROM artifacts WHERE id=?",
                (source["artifact_id"],)).fetchone()
            active = conn.execute(
                "SELECT 1 FROM jobs WHERE artifact_id=? AND "
                "status IN ('queued','reserved','processing','retry') LIMIT 1",
                (source["artifact_id"],)).fetchone()
            if active and not force:
                raise JobConflict(
                    "an active job owns this branch; request an explicit fork "
                    "with independent ownership to replace the head")
            if force and (not isinstance(fork_owner, str) or not fork_owner.strip()):
                raise InvalidRequest("an explicit fork requires a fork_owner")
            current_head = artifact["branch_head_revision_id"] or artifact["accepted_revision_id"]
            if current_head != expected_head:
                raise RevisionConflict("branch head changed during branch creation")
            revision = self.add_revision(
                artifact_id=source["artifact_id"], blob_id=source["blob_id"],
                status="candidate", parent_revision_id=source["id"],
                prompt="Branch from revision " + str(source["number"]),
                annotation_ids=source["source_annotation_ids"], conn=conn)
            conn.execute(
                "UPDATE artifacts SET branch_head_revision_id=?, updated_at=? WHERE id=?",
                (revision["id"], utc_now(), source["artifact_id"]))
        return self.get_revision(revision["id"])

    def set_branch_head(self, revision_id: str, *, expected_head: str | None = None,
                        force: bool = False, fork_owner: str | None = None) -> dict:
        """Compare-and-swap the editable branch head.

        A normal branch may not replace the head while a job is active. An
        explicit fork (force + fork_owner) may, but an in-flight job that later
        commits will detect the changed head and report a branch conflict.
        """
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM revisions WHERE id=?", (revision_id,)).fetchone()
            if row is None:
                raise NotFound("revision not found")
            if row["status"] != "candidate":
                raise InvalidRequest("only a candidate can be an editable branch head")
            artifact = conn.execute(
                "SELECT branch_head_revision_id FROM artifacts WHERE id=?",
                (row["artifact_id"],)).fetchone()
            active = conn.execute(
                "SELECT 1 FROM jobs WHERE artifact_id=? AND "
                "status IN ('queued','reserved','processing','retry') LIMIT 1",
                (row["artifact_id"],)).fetchone()
            if active and not force:
                raise JobConflict(
                    "an active job owns this branch; request an explicit fork "
                    "with independent ownership to replace the head")
            if force and (not isinstance(fork_owner, str) or not fork_owner.strip()):
                raise InvalidRequest("an explicit fork requires a fork_owner")
            if expected_head is not None and artifact["branch_head_revision_id"] != expected_head:
                raise RevisionConflict("branch head changed during branch creation")
            conn.execute(
                "UPDATE artifacts SET branch_head_revision_id=?, updated_at=? WHERE id=?",
                (revision_id, utc_now(), row["artifact_id"]))
        return self.get_revision(revision_id)

    def clear_branch_head(self, artifact_id: str) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE artifacts SET branch_head_revision_id=NULL, updated_at=? WHERE id=?",
                (utc_now(), artifact_id))

    def accept_revision_atomic(self, revision_id: str, *, clear_head: bool = False) -> dict:
        """Accept a candidate or restore an accepted revision in one transaction.

        Accepted revisions are immutable: restoring an earlier accepted revision
        only moves the artifact pointer; it never rewrites that revision's status.
        """
        from ..core.revisions import check_transition
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM revisions WHERE id=?", (revision_id,)).fetchone()
            if row is None:
                raise NotFound("revision not found")
            if row["status"] != "accepted":
                check_transition(row["status"], "accepted")
                conn.execute("UPDATE revisions SET status='accepted' WHERE id=?", (revision_id,))
            conn.execute("UPDATE artifacts SET accepted_revision_id=?, updated_at=? WHERE id=?",
                         (revision_id, utc_now(), row["artifact_id"]))
            if clear_head:
                conn.execute(
                    "UPDATE artifacts SET branch_head_revision_id=NULL, updated_at=? WHERE id=?",
                    (utc_now(), row["artifact_id"]))
        return self.get_revision(revision_id)

    def reject_revision_atomic(self, revision_id: str) -> dict:
        from ..core.revisions import check_transition
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM revisions WHERE id=?", (revision_id,)).fetchone()
            if row is None:
                raise NotFound("revision not found")
            check_transition(row["status"], "rejected")
            conn.execute("UPDATE revisions SET status='rejected' WHERE id=?", (revision_id,))
            conn.execute(
                "UPDATE artifacts SET branch_head_revision_id=NULL, updated_at=? "
                "WHERE id=? AND branch_head_revision_id=?",
                (utc_now(), row["artifact_id"], revision_id))
        return self.get_revision(revision_id)

    # ----------------------------------------------------------- annotations
    def add_annotations(self, rows: list[dict]) -> list[dict]:
        created = []
        with self.db.transaction() as conn:
            for row in rows:
                entry = dict(row)
                entry.setdefault("id", uuid.uuid4().hex)
                entry.setdefault("created_at", utc_now())
                conn.execute(
                    "INSERT INTO annotations(id,artifact_id,revision_id,comment,kind,mask_blob_id,geometry,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (entry["id"], entry["artifact_id"], entry["revision_id"], entry["comment"],
                     entry.get("kind", "region"), entry.get("mask_blob_id"),
                     json.dumps(entry.get("geometry", {})), entry["created_at"]))
                created.append(entry)
        return created

    def update_annotation(self, annotation_id: str, *, comment: str | None = None,
                          geometry: dict | None = None) -> dict:
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM annotations WHERE id=?", (annotation_id,)).fetchone()
            if row is None:
                raise NotFound("annotation not found")
            updates = {}
            if comment is not None:
                if not comment.strip() or len(comment) > 4000:
                    raise InvalidRequest("annotation comment must be 1-4000 chars")
                updates["comment"] = comment.strip()
            if geometry is not None:
                updates["geometry"] = json.dumps(geometry)
            if updates:
                sets = ",".join(f"{key}=?" for key in updates)
                conn.execute(f"UPDATE annotations SET {sets} WHERE id=?",
                             (*updates.values(), annotation_id))
        return self._present_annotation(
            self.db.connect().execute("SELECT * FROM annotations WHERE id=?", (annotation_id,)).fetchone())

    def delete_annotation(self, annotation_id: str) -> dict:
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM annotations WHERE id=?", (annotation_id,)).fetchone()
            if row is None:
                raise NotFound("annotation not found")
            for job in conn.execute(
                    "SELECT id,annotation_ids FROM jobs WHERE status IN "
                    "('queued','reserved','processing','retry')").fetchall():
                if annotation_id in _json(job["annotation_ids"], []):
                    raise JobConflict("annotation is used by an active job")
            conn.execute("DELETE FROM annotations WHERE id=?", (annotation_id,))
        return self._present_annotation(row)

    def _present_annotation(self, row: sqlite3.Row | dict) -> dict:
        result = dict(row)
        result["geometry"] = _json(result.get("geometry"), {})
        return result  # never includes mask binary — referenced by mask_blob_id only

    def list_annotations(self, artifact_id: str, revision_id: str | None = None) -> list[dict]:
        conn = self.db.connect()
        if revision_id:
            rows = conn.execute(
                "SELECT * FROM annotations WHERE artifact_id=? AND revision_id=? ORDER BY created_at,id",
                (artifact_id, revision_id)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM annotations WHERE artifact_id=? ORDER BY created_at,id",
                (artifact_id,)).fetchall()
        return [self._present_annotation(r) for r in rows]

    def annotations_by_ids(self, ids: list[str]) -> dict[str, dict]:
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = self.db.connect().execute(
            f"SELECT * FROM annotations WHERE id IN ({placeholders})", ids).fetchall()
        return {r["id"]: self._present_annotation(r) for r in rows}

    # ------------------------------------------------------------------ jobs
    def create_job(self, *, artifact_id: str, base_revision_id: str, annotation_ids: list[str],
                   execution_type: str = "provider_edit", prompt: str = "",
                   assigned_agent_id: str | None = None, assigned_provider_id: str | None = None,
                   idempotency_key: str, max_attempts: int = 3) -> dict:
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM jobs WHERE idempotency_key=?",
                                    (idempotency_key,)).fetchone()
            if existing is not None:
                return dict(existing)
            revision = conn.execute(
                "SELECT * FROM revisions WHERE id=? AND artifact_id=?",
                (base_revision_id, artifact_id)).fetchone()
            if revision is None:
                raise InvalidRequest("base revision does not belong to artifact")
            artifact = conn.execute(
                "SELECT accepted_revision_id, branch_head_revision_id FROM artifacts WHERE id=?",
                (artifact_id,)).fetchone()
            is_accepted = revision["status"] == "accepted" and \
                revision["id"] == artifact["accepted_revision_id"]
            is_branch_head = revision["status"] == "candidate" and \
                revision["id"] == artifact["branch_head_revision_id"]
            if not (is_accepted or is_branch_head):
                raise RevisionConflict(
                    "base revision must be the accepted revision or the active branch head")
            if conn.execute(
                "SELECT 1 FROM jobs WHERE artifact_id=? AND status IN ('queued','reserved','processing','retry')",
                    (artifact_id,)).fetchone():
                raise JobConflict("an active edit already exists for this artifact; retry after it settles")
            found = conn.execute(
                f"SELECT id,revision_id FROM annotations WHERE id IN ({','.join('?' for _ in annotation_ids)})",
                annotation_ids).fetchall() if annotation_ids else []
            if len(found) != len(set(annotation_ids)) or any(
                    r["revision_id"] != base_revision_id for r in found):
                raise InvalidRequest("unknown or stale annotation IDs")
            job_id = uuid.uuid4().hex
            now = utc_now()
            try:
                conn.execute(
                    "INSERT INTO jobs(id,artifact_id,base_revision_id,execution_type,status,"
                    "assigned_agent_id,assigned_provider_id,prompt,annotation_ids,attempt,max_attempts,"
                    "idempotency_key,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (job_id, artifact_id, base_revision_id, execution_type, "queued",
                     assigned_agent_id, assigned_provider_id, prompt, json.dumps(annotation_ids),
                     0, max_attempts, idempotency_key, now, now))
            except sqlite3.IntegrityError as exc:
                raise JobConflict("an active edit already exists for this artifact") from exc
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> dict:
        row = self.db.connect().execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise NotFound("job not found")
        return self._present_job(row)

    def _present_job(self, row: sqlite3.Row | dict) -> dict:
        result = dict(row)
        result["annotation_ids"] = _json(result.get("annotation_ids"), [])
        return result

    def list_jobs(self, limit: int = 100) -> list[dict]:
        rows = self.db.connect().execute(
            "SELECT * FROM jobs ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)).fetchall()
        return [self._present_job(r) for r in rows]

    def checkpoints(self, job_id: str, *, conn=None) -> list[dict]:
        source = conn or self.db.connect()
        rows = source.execute(
            "SELECT annotation_id, position, revision_id, created_at FROM job_checkpoints "
            "WHERE job_id=? ORDER BY position", (job_id,)).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _assert_lease(row, owner: str, fencing_token: int) -> None:
        if row is None or row["status"] != "processing" or row["lease_owner"] != owner:
            raise LeaseExpired("job is not held by this owner")
        if fencing_token is None or row["fencing_token"] != fencing_token:
            raise LeaseExpired("a valid fencing token is required")
        if not row["lease_expires_at"] or row["lease_expires_at"] <= utc_now():
            raise LeaseExpired("lease has expired")

    def verify_lease(self, job_id: str, owner: str, fencing_token: int | None = None) -> bool:
        row = self.db.connect().execute(
            "SELECT status, lease_owner, lease_expires_at, fencing_token FROM jobs WHERE id=?",
            (job_id,)).fetchone()
        if row is None or row["status"] != "processing" or row["lease_owner"] != owner:
            return False
        if not row["lease_expires_at"] or row["lease_expires_at"] <= utc_now():
            return False
        return fencing_token is None or row["fencing_token"] == fencing_token

    def claim_job(self, job_id: str, owner: str, lease_seconds: int) -> dict | None:
        now = utc_now()
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise NotFound("job not found")
            if row["status"] not in ("queued", "retry", "reserved"):
                return None
            if row["assigned_agent_id"] and row["assigned_agent_id"] != owner:
                raise AuthorizationError("job is assigned to a different agent")
            if row["lease_owner"] and row["lease_owner"] != owner and row["lease_expires_at"] > now:
                return None
            cur = conn.execute(
                "UPDATE jobs SET status='processing', lease_owner=?, lease_expires_at=?, "
                "fencing_token=fencing_token+1, attempt=attempt+1, "
                "started_at=COALESCE(started_at,?), updated_at=? "
                "WHERE id=? AND status IN ('queued','retry','reserved')",
                (owner, _plus(lease_seconds), now, now, job_id))
            if cur.rowcount != 1:
                return None
        return self.get_job(job_id)

    def renew_lease(self, job_id: str, owner: str, lease_seconds: int,
                    fencing_token: int | None = None) -> bool:
        now = utc_now()
        with self.db.transaction() as conn:
            if fencing_token is not None:
                current = conn.execute(
                    "SELECT fencing_token FROM jobs WHERE id=?", (job_id,)).fetchone()
                if current is None or current["fencing_token"] != fencing_token:
                    return False
            cur = conn.execute(
                "UPDATE jobs SET lease_expires_at=?, updated_at=? WHERE id=? AND lease_owner=? "
                "AND status='processing' AND lease_expires_at>?",
                (_plus(lease_seconds), now, job_id, owner, now))
            return cur.rowcount == 1

    def release_job(self, job_id: str, owner: str, fencing_token: int | None = None) -> bool:
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            self._assert_lease(row, owner, fencing_token)
            cur = conn.execute(
                "UPDATE jobs SET status='retry', lease_owner=NULL, lease_expires_at=NULL, updated_at=? "
                "WHERE id=? AND lease_owner=? AND status='processing'", (utc_now(), job_id, owner))
            return cur.rowcount == 1

    def update_job_owner(self, job_id: str, owner: str, **fields) -> dict:
        allowed = {"assigned_agent_id", "assigned_provider_id", "prompt", "status"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return self.get_job(job_id)
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=? AND lease_owner=? AND status='processing'",
                               (job_id, owner)).fetchone()
            if row is None:
                raise LeaseExpired("job is not held by this lease owner")
            sets = ",".join(f"{k}=?" for k in updates)
            conn.execute(f"UPDATE jobs SET {sets},updated_at=? WHERE id=?",
                         (*updates.values(), utc_now(), job_id))
        return self.get_job(job_id)

    def fail_job(self, job_id: str, owner: str, code: str, message: str,
                 fencing_token: int | None = None) -> dict:
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=? AND lease_owner=?", (job_id, owner)).fetchone()
            self._assert_lease(row, owner, fencing_token)
            attempt = row["attempt"]
            completed = self.checkpoints(job_id, conn=conn)
            retry = attempt < row["max_attempts"] and code in RETRYABLE_CODES
            status = "retry" if retry else "failed"
            conn.execute(
                "UPDATE jobs SET status=?,error_code=?,error_message=?,completed_at=?,"
                "lease_owner=NULL,lease_expires_at=NULL,updated_at=? WHERE id=?",
                (status, code, message[:2000], None if retry else utc_now(), utc_now(), job_id))
            if status == "failed":
                conn.execute(
                    "UPDATE jobs SET error_message=? WHERE id=?",
                    (f"{message[:1500]} (completed {len(completed)}/{len(_json(row['annotation_ids'], []))} annotations)",
                     job_id))
        return self.get_job(job_id)

    def commit_candidate(self, job_id: str, owner: str, fencing_token: int | None,
                         annotation_id: str, position: int, *, blob_id: str,
                         provider_id: str | None, model_id: str | None,
                         prompt: str, parent_revision_id: str) -> dict:
        """Fenced, atomic commit of one annotation's candidate AND its checkpoint."""
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None or row["status"] != "processing" or row["lease_owner"] != owner or \
                    (fencing_token is not None and row["fencing_token"] != fencing_token) or \
                    not row["lease_expires_at"] or row["lease_expires_at"] <= utc_now():
                raise LeaseExpired("stale lease cannot commit a candidate")
            existing = conn.execute(
                "SELECT revision_id FROM job_checkpoints WHERE job_id=? AND annotation_id=?",
                (job_id, annotation_id)).fetchone()
            if existing is not None:
                return self.get_revision(existing["revision_id"])
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM job_checkpoints WHERE job_id=?", (job_id,)).fetchone()["n"]
            if count != position:
                raise InvalidRequest("checkpoint sequence is not contiguous")
            revision = self.add_revision(
                artifact_id=row["artifact_id"], blob_id=blob_id, status="candidate",
                parent_revision_id=parent_revision_id, job_id=job_id,
                provider_id=provider_id, model_id=model_id, prompt=prompt,
                annotation_ids=[annotation_id], conn=conn)
            conn.execute(
                "INSERT INTO job_checkpoints(job_id,annotation_id,position,revision_id,created_at) "
                "VALUES(?,?,?,?,?)", (job_id, annotation_id, position, revision["id"], utc_now()))
            conn.execute(
                "UPDATE jobs SET final_candidate_revision_id=?, updated_at=? WHERE id=?",
                (revision["id"], utc_now(), job_id))
        return revision

    def complete_job(self, job_id: str, owner: str, revision_id: str | None = None,
                     fencing_token: int | None = None,
                     *, require_all_checkpoints: bool = True) -> dict:
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None or row["status"] != "processing":
                raise LeaseExpired("job is not held by this owner")
            self._assert_lease(row, owner, fencing_token)
            checkpoints = self.checkpoints(job_id, conn=conn)
            expected = _json(row["annotation_ids"], [])
            if require_all_checkpoints:
                if [c["annotation_id"] for c in checkpoints] != expected or \
                        [c["position"] for c in checkpoints] != list(range(len(expected))):
                    raise InvalidRequest(
                        f"batch is incomplete: {len(checkpoints)}/{len(expected)} annotations committed")
                final = checkpoints[-1]["revision_id"] if checkpoints else None
            else:
                final = revision_id
            base_revision = conn.execute(
                "SELECT status FROM revisions WHERE id=?", (row["base_revision_id"],)).fetchone()
            branch_conflict = False
            if final and base_revision and base_revision["status"] == "candidate":
                head = conn.execute(
                    "SELECT branch_head_revision_id FROM artifacts WHERE id=?",
                    (row["artifact_id"],)).fetchone()
                if head and head["branch_head_revision_id"] == row["base_revision_id"]:
                    conn.execute(
                        "UPDATE artifacts SET branch_head_revision_id=?, updated_at=? WHERE id=?",
                        (final, utc_now(), row["artifact_id"]))
                else:
                    # Preserve the generated candidate, but never hijack the
                    # human's newer branch head.
                    branch_conflict = True
            conn.execute(
                "UPDATE jobs SET status='completed', completed_at=?, lease_owner=NULL,"
                "lease_expires_at=NULL, final_candidate_revision_id=?, "
                "updated_at=?, error_code=?, error_message=? WHERE id=?",
                (utc_now(), final, utc_now(),
                 "branch_conflict" if branch_conflict else None,
                 "branch head changed while job was in flight; candidate preserved"
                 if branch_conflict else None, job_id))
        return self.get_job(job_id)

    def complete_agent_candidate(self, job_id: str, owner: str, fencing_token: int,
                                 *, blob_id: str, parent_revision_id: str,
                                 prompt: str, provider_id: str, model_id: str) -> dict:
        """Atomic agent publish: revision + completion under one fenced transaction."""
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None or row["status"] != "processing":
                raise LeaseExpired("job is not held by this owner")
            self._assert_lease(row, owner, fencing_token)
            if row["assigned_agent_id"] and row["assigned_agent_id"] != owner:
                raise AuthorizationError("job is assigned to a different agent")
            revision = self.add_revision(
                artifact_id=row["artifact_id"], blob_id=blob_id, status="candidate",
                parent_revision_id=parent_revision_id, job_id=job_id,
                provider_id=provider_id, model_id=model_id, prompt=prompt, conn=conn)
            base = conn.execute("SELECT status FROM revisions WHERE id=?",
                                (row["base_revision_id"],)).fetchone()
            head = conn.execute(
                "SELECT branch_head_revision_id FROM artifacts WHERE id=?",
                (row["artifact_id"],)).fetchone()
            branch_conflict = bool(base and base["status"] == "candidate" and
                                   (not head or head["branch_head_revision_id"] != row["base_revision_id"]))
            if base and base["status"] == "candidate" and not branch_conflict:
                conn.execute(
                    "UPDATE artifacts SET branch_head_revision_id=?, updated_at=? WHERE id=?",
                    (revision["id"], utc_now(), row["artifact_id"]))
            conn.execute(
                "UPDATE jobs SET status='completed', completed_at=?, lease_owner=NULL,"
                "lease_expires_at=NULL, final_candidate_revision_id=?, updated_at=?, "
                "error_code=?, error_message=? WHERE id=?",
                (utc_now(), revision["id"], utc_now(),
                 "branch_conflict" if branch_conflict else None,
                 "branch head changed while agent task was in flight; candidate preserved"
                 if branch_conflict else None, job_id))
        return revision

    def cancel_job(self, job_id: str) -> dict:
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise NotFound("job not found")
            if row["status"] not in ("queued", "retry", "reserved"):
                raise JobConflict("only queued jobs can be cancelled; confirm cancellation on holders")
            conn.execute("UPDATE jobs SET status='cancelled',completed_at=?,updated_at=? WHERE id=?",
                         (utc_now(), utc_now(), job_id))
        return self.get_job(job_id)

    def request_cancel(self, job_id: str) -> dict:
        """Cancellation requested; the worker confirms before status becomes cancelled."""
        with self.db.transaction() as conn:
            row = conn.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise NotFound("job not found")
            if row["status"] == "processing":
                conn.execute("UPDATE jobs SET error_code=?,updated_at=? WHERE id=?",
                             ("cancel_requested", utc_now(), job_id))
                return self.get_job(job_id)
        return self.cancel_job(job_id)

    def recover_jobs(self) -> list[dict]:
        """Reconcile in-flight work from per-annotation checkpoints.

        A single committed candidate never makes a multi-annotation batch
        complete. Only a contiguous checkpoint sequence covering every expected
        annotation can be completed; partial work is retained for resume.
        """
        recovered = []
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE status IN ('reserved','processing')").fetchall()
            for row in rows:
                expected = _json(row["annotation_ids"], [])
                checkpoints = self.checkpoints(row["id"], conn=conn)
                ids = [c["annotation_id"] for c in checkpoints]
                positions = [c["position"] for c in checkpoints]
                contiguous = ids == expected[:len(ids)] and positions == list(range(len(ids)))
                if contiguous and len(ids) == len(expected):
                    status, code, message = "completed", None, None
                    final = checkpoints[-1]["revision_id"] if checkpoints else None
                elif not contiguous and checkpoints:
                    status = "failed"
                    code = "checkpoint_sequence_invalid"
                    message = "Checkpoint sequence does not match the expected annotation order."
                    final = None
                elif checkpoints and row["attempt"] >= row["max_attempts"]:
                    status = "failed"
                    code = "partial_batch"
                    message = "Batch stopped with some annotations completed; partial output preserved."
                    final = None
                elif row["attempt"] < row["max_attempts"] or checkpoints:
                    status, code, message, final = "retry", None, None, None
                else:
                    status = "failed"
                    code = "lease_expired"
                    message = "Worker lease expired before any candidate was committed."
                    final = None
                if status == "completed" and final:
                    base_revision = conn.execute(
                        "SELECT status FROM revisions WHERE id=?",
                        (row["base_revision_id"],)).fetchone()
                    if base_revision and base_revision["status"] == "candidate":
                        head = conn.execute(
                            "SELECT branch_head_revision_id FROM artifacts WHERE id=?",
                            (row["artifact_id"],)).fetchone()
                        if head and head["branch_head_revision_id"] == row["base_revision_id"]:
                            conn.execute(
                                "UPDATE artifacts SET branch_head_revision_id=?, updated_at=? WHERE id=?",
                                (final, utc_now(), row["artifact_id"]))
                        else:
                            status, code = "completed", "branch_conflict"
                            message = ("branch head changed while job was in flight; "
                                       "candidate preserved")
                conn.execute(
                    "UPDATE jobs SET status=?, error_code=?, error_message=?, lease_owner=NULL,"
                    "lease_expires_at=NULL, final_candidate_revision_id=COALESCE(?,final_candidate_revision_id),"
                    "updated_at=?, completed_at=? WHERE id=?",
                    (status, code, message, final, utc_now(),
                     utc_now() if status in ("failed", "completed", "conflicted") else None, row["id"]))
                if status == "failed" and checkpoints:
                    conn.execute(
                        "UPDATE jobs SET error_message=? WHERE id=?",
                        (f"{message} Completed {len(checkpoints)}/{len(expected)} annotations.", row["id"]))
                recovered.append(self._present_job(
                    conn.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()))
        return recovered

    # ---------------------------------------------------------------- events
    def emit_event(self, event_type: str, *, artifact_id: str | None = None,
                   job_id: str | None = None, revision_id: str | None = None,
                   payload: dict | None = None) -> dict:
        event_id = uuid.uuid4().hex
        body = {"event_id": event_id, "type": event_type, "artifact_id": artifact_id,
                "job_id": job_id, "revision_id": revision_id,
                "created_at": utc_now(), "data": payload or {}}
        with self.db.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO job_events(event_id,type,artifact_id,job_id,revision_id,payload,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (event_id, event_type, artifact_id, job_id, revision_id,
                 json.dumps(body), body["created_at"]))
            body["seq"] = cur.lastrowid
        self.prune_events(self.event_history_limit)
        return body

    def list_events(self, after: int = 0, limit: int = 200,
                    job_id: str | None = None) -> list[dict]:
        conn = self.db.connect()
        if job_id:
            rows = conn.execute(
                "SELECT seq,payload FROM job_events WHERE seq>? AND job_id=? ORDER BY seq LIMIT ?",
                (after, job_id, limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT seq,payload FROM job_events WHERE seq>? ORDER BY seq LIMIT ?",
                (after, limit)).fetchall()
        result = []
        for row in rows:
            item = json.loads(row["payload"])
            item["seq"] = row["seq"]
            result.append(item)
        return result

    def event_seq_range(self) -> tuple[int, int]:
        row = self.db.connect().execute(
            "SELECT COALESCE(MIN(seq),0) AS lo, COALESCE(MAX(seq),0) AS hi FROM job_events").fetchone()
        return int(row["lo"]), int(row["hi"])

    def max_event_seq(self) -> int:
        return self.event_seq_range()[1]

    def prune_events(self, keep: int | None = None) -> None:
        if keep is None:
            return
        with self.db.transaction() as conn:
            threshold = conn.execute(
                "SELECT COALESCE(MAX(seq),0) FROM job_events").fetchone()[0] - keep
            if threshold > 0:
                conn.execute("DELETE FROM job_events WHERE seq<=?", (threshold,))

    # ---------------------------------------------------------------- agents
    def register_agent(self, agent_id: str, name: str, capabilities: list[str],
                       harness: str = "generic", token_hash: str = "") -> dict:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO agent_sessions(id,agent_name,capabilities,harness,token_hash,created_at,last_seen_at) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET agent_name=excluded.agent_name,"
                "capabilities=excluded.capabilities,harness=excluded.harness,last_seen_at=excluded.last_seen_at",
                (agent_id, name, json.dumps(capabilities), harness, token_hash, utc_now(), utc_now()))
        return self.get_agent(agent_id)

    def get_agent(self, agent_id: str) -> dict:
        row = self.db.connect().execute("SELECT * FROM agent_sessions WHERE id=?", (agent_id,)).fetchone()
        if row is None:
            raise NotFound("agent not registered")
        result = dict(row)
        result["capabilities"] = _json(result.get("capabilities"), [])
        return result


RETRYABLE_CODES = {
    "provider_unavailable", "provider_timeout", "rate_limited", "storage_failure", "lease_expired"}


def _EXT_FOR_MIME(mime: str) -> str:
    return {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}.get(mime, ".png")


class _nullcontext:
    def __init__(self, value):
        self.value = value

    def __enter__(self):
        return self.value

    def __exit__(self, *args):
        return False

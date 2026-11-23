"""One-way importer from the legacy JSON reference store into SQLite.

Originals are NEVER deleted or overwritten. A report with record counts is
returned so the migration can be verified before old files are retired.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from ..core.validation import from_bytes
from .repository import Repository

_ID = re.compile(r"^[a-f0-9]{32}$")


def import_legacy(data_dir: Path, repo: Repository, cfg) -> dict:
    meta_files = sorted((data_dir).glob("*/meta.json"))
    report = {"meta_files_found": len(meta_files), "artifacts_imported": 0,
              "annotations_imported": 0, "submissions_found": 0, "submissions_imported": 0,
              "skipped": [], "originals_preserved": True}
    id_map: dict[str, int] = {}

    for path in meta_files:
        try:
            meta = json.loads(path.read_text())
            artifact_id = meta.get("id", "")
            if not _ID.fullmatch(artifact_id):
                raise ValueError("invalid artifact id")
            if repo.db.connect().execute("SELECT 1 FROM artifacts WHERE id=?", (artifact_id,)).fetchone():
                raise ValueError("already imported")
            revisions = meta.get("revisions") or []
            if not revisions:
                raise ValueError("no revisions")
            last = revisions[-1]
            raw = (path.parent / last["file"]).read_bytes()
            decoded = from_bytes(raw, last["mime"], cfg)
            repo.create_artifact_with_revision(artifact_id, meta.get("prompt", ""),
                                               meta.get("operation", "import"), decoded)
            for number, rev in enumerate(revisions, start=1):
                if number == 1:
                    continue
                rev_raw = (path.parent / rev["file"]).read_bytes()
                rev_decoded = from_bytes(rev_raw, rev["mime"], cfg)
                blob_id = repo.put_blob(rev_decoded, kind="image")
                repo.add_revision(artifact_id=artifact_id, blob_id=blob_id, status="candidate",
                                  number=number, parent_revision_id=None,
                                  annotation_ids=rev.get("source_annotation_ids", []))
            accepted_number = int(meta.get("revision", len(revisions)))
            try:
                accepted = repo.get_revision_by_number(artifact_id, accepted_number)
                repo.accept_revision_atomic(accepted["id"])
            except Exception:
                pass
            id_map[artifact_id] = accepted_number
            rows = []
            for ann in meta.get("annotations", []):
                mask_blob_id = None
                from ..core.masks import geometry_from_mask_png
                if ann.get("mask_data_url"):
                    from ..core.validation import decode_mask
                    mask = decode_mask(ann["mask_data_url"], cfg, (decoded.width, decoded.height))
                    mask_blob_id = repo.put_blob(mask, kind="mask")
                    geometry = geometry_from_mask_png(mask.raw).as_dict()
                else:
                    geometry = {}
                aid = ann.get("id") if _ID.fullmatch(ann.get("id", "")) else None
                rows.append({"id": aid, "artifact_id": artifact_id,
                             "revision_id": repo.get_revision_by_number(
                                 artifact_id, int(ann.get("revision", 1)))["id"],
                             "comment": ann.get("comment", ""), "kind": ann.get("kind", "region"),
                             "mask_blob_id": mask_blob_id, "geometry": geometry})
            if rows:
                try:
                    repo.add_annotations(rows)
                    report["annotations_imported"] += len(rows)
                except Exception as exc:
                    report["skipped"].append(f"{artifact_id}: annotations ({type(exc).__name__})")
            report["artifacts_imported"] += 1
        except Exception as exc:
            report["skipped"].append(f"{path.parent.name}: {type(exc).__name__}: {exc}")

    queue_file = data_dir / "submissions.json"
    if queue_file.exists():
        try:
            submissions = json.loads(queue_file.read_text())
            report["submissions_found"] = len(submissions)
            for old in submissions:
                artifact_id = old.get("image_id", "")
                if artifact_id not in id_map:
                    report["skipped"].append(f"submission {old.get('id','?')}: artifact not imported")
                    continue
                status = old.get("status", "queued")
                status = "retry" if status in ("reserved", "processing") else status
                job = repo.create_job(
                    artifact_id=artifact_id,
                    base_revision_id=repo.get_revision_by_number(artifact_id, id_map[artifact_id])["id"],
                    annotation_ids=old.get("annotation_ids", []),
                    idempotency_key="legacy:" + old.get("id", ""))
                if status != "queued":
                    repo.db.connect().execute("UPDATE jobs SET status=? WHERE id=?", (status, job["id"]))
                report["submissions_imported"] += 1
        except Exception as exc:
            report["skipped"].append(f"submissions.json: {type(exc).__name__}: {exc}")
    return report

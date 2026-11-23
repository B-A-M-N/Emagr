"""SQLite persistence: WAL, foreign keys, busy timeout, transactional claims.

One connection per thread (ThreadingHTTPServer). All state transitions that
matter for concurrency use BEGIN IMMEDIATE so they are serialized in the DB,
not by a process-local lock.
"""
from __future__ import annotations

import contextlib
import sqlite3
import threading
from pathlib import Path

SCHEMA_VERSION = 3

DDL = """
CREATE TABLE IF NOT EXISTS blobs (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    mime        TEXT NOT NULL,
    width       INTEGER NOT NULL,
    height      INTEGER NOT NULL,
    byte_size   INTEGER NOT NULL,
    sha256      TEXT NOT NULL,
    path        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS artifacts (
    id                  TEXT PRIMARY KEY,
    owner               TEXT NOT NULL DEFAULT 'human',
    accepted_revision_id TEXT,
    branch_head_revision_id TEXT REFERENCES revisions(id),
    prompt              TEXT NOT NULL DEFAULT '',
    operation           TEXT NOT NULL DEFAULT 'import',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS revisions (
    id                  TEXT PRIMARY KEY,
    artifact_id         TEXT NOT NULL REFERENCES artifacts(id),
    parent_revision_id  TEXT REFERENCES revisions(id),
    job_id              TEXT,
    provider_id         TEXT,
    model_id            TEXT,
    prompt              TEXT NOT NULL DEFAULT '',
    source_annotation_ids TEXT NOT NULL DEFAULT '[]',
    blob_id             TEXT NOT NULL REFERENCES blobs(id),
    status              TEXT NOT NULL CHECK(status IN ('preview','candidate','accepted','rejected')),
    number              INTEGER NOT NULL,
    created_at          TEXT NOT NULL,
    UNIQUE(artifact_id, number)
);

CREATE TABLE IF NOT EXISTS annotations (
    id             TEXT PRIMARY KEY,
    artifact_id    TEXT NOT NULL REFERENCES artifacts(id),
    revision_id    TEXT NOT NULL REFERENCES revisions(id),
    comment        TEXT NOT NULL,
    kind           TEXT NOT NULL DEFAULT 'region',
    mask_blob_id   TEXT REFERENCES blobs(id),
    geometry       TEXT NOT NULL DEFAULT '{}',
    created_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id                    TEXT PRIMARY KEY,
    artifact_id           TEXT NOT NULL REFERENCES artifacts(id),
    base_revision_id      TEXT NOT NULL REFERENCES revisions(id),
    execution_type        TEXT NOT NULL CHECK(execution_type IN ('provider_edit','agent_task')),
    status                TEXT NOT NULL CHECK(status IN
        ('queued','reserved','processing','retry','completed','failed','cancelled')),
    assigned_agent_id     TEXT,
    assigned_provider_id  TEXT,
    prompt                TEXT NOT NULL DEFAULT '',
    annotation_ids        TEXT NOT NULL DEFAULT '[]',
    attempt               INTEGER NOT NULL DEFAULT 0,
    max_attempts          INTEGER NOT NULL DEFAULT 3,
    idempotency_key       TEXT NOT NULL UNIQUE,
    lease_owner           TEXT,
    lease_expires_at      TEXT,
    fencing_token         INTEGER NOT NULL DEFAULT 0,
    final_candidate_revision_id TEXT,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL,
    started_at            TEXT,
    completed_at          TEXT,
    error_code            TEXT,
    error_message         TEXT
);

-- DB-enforced single writer per artifact: closes the double-accept race even
-- across independent worker processes.
CREATE UNIQUE INDEX IF NOT EXISTS jobs_one_active_per_artifact
    ON jobs(artifact_id)
    WHERE status IN ('queued','reserved','processing','retry');

CREATE INDEX IF NOT EXISTS jobs_status_idx ON jobs(status, created_at);

-- Per-annotation progress. Recovery uses these checkpoints, never the mere
-- existence of one revision, to decide whether a batch is complete.
CREATE TABLE IF NOT EXISTS job_checkpoints (
    job_id        TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    annotation_id TEXT NOT NULL,
    position      INTEGER NOT NULL,
    revision_id   TEXT NOT NULL REFERENCES revisions(id),
    created_at    TEXT NOT NULL,
    PRIMARY KEY (job_id, annotation_id)
);
CREATE INDEX IF NOT EXISTS job_checkpoints_order ON job_checkpoints(job_id, position);

CREATE TABLE IF NOT EXISTS job_events (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id    TEXT NOT NULL UNIQUE,
    type        TEXT NOT NULL,
    artifact_id TEXT,
    job_id      TEXT,
    revision_id TEXT,
    payload     TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS job_events_job_idx ON job_events(job_id, seq);

CREATE TABLE IF NOT EXISTS agent_sessions (
    id            TEXT PRIMARY KEY,
    agent_name    TEXT NOT NULL,
    capabilities  TEXT NOT NULL DEFAULT '[]',
    harness       TEXT NOT NULL DEFAULT 'generic',
    token_hash    TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL
);
"""


class Database:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30.0, isolation_level=None,
                                   check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = conn
        return conn

    def init_schema(self) -> None:
        conn = self.connect()
        conn.executescript(DDL)
        # v1 databases predate fencing tokens and checkpoints. Add columns
        # in place; in-flight v1 jobs have no checkpoints and will be retried,
        # never falsely completed by recovery.
        columns = {row[1] for row in conn.execute("PRAGMA table_info(jobs)")}
        if "fencing_token" not in columns:
            conn.execute("ALTER TABLE jobs ADD COLUMN fencing_token INTEGER NOT NULL DEFAULT 0")
        if "final_candidate_revision_id" not in columns:
            conn.execute("ALTER TABLE jobs ADD COLUMN final_candidate_revision_id TEXT")
        artifact_columns = {row[1] for row in conn.execute("PRAGMA table_info(artifacts)")}
        if "branch_head_revision_id" not in artifact_columns:
            conn.execute("ALTER TABLE artifacts ADD COLUMN branch_head_revision_id TEXT")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version < SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    @contextlib.contextmanager
    def transaction(self, *, immediate: bool = True):
        """BEGIN IMMEDIATE takes the write lock up front — no lost updates."""
        conn = self.connect()
        conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

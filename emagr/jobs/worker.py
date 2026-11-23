"""Restartable background worker. Independent of the browser and of any agent CLI."""
from __future__ import annotations

import json
import logging
import threading
import uuid

from .coordinator import JobCoordinator

LOG = logging.getLogger("emagr.worker")


def structured_log(event: str, **fields) -> None:
    """Structured log lines; never includes credentials or image payloads."""
    safe = {k: v for k, v in fields.items() if k not in {"data_url", "token", "authorization"}}
    LOG.warning(json.dumps({"event": event, **safe}, default=str))


class BackgroundWorker:
    def __init__(self, service, cfg, poll_interval: float = 1.0):
        self.service = service
        self.cfg = cfg
        self.coordinator = JobCoordinator(service, cfg)
        self.owner = "worker-" + uuid.uuid4().hex[:12]
        self.poll_interval = poll_interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="emagr-worker")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=max(2.0, self.poll_interval * 3))

    def run_once(self) -> dict | None:
        job = self.coordinator.claim_next(self.owner)
        if job is None:
            return None
        try:
            return self.service.execute_job(job, self.owner)
        except Exception as exc:
            structured_log("job_execution_failed", job_id=job["id"],
                           artifact_id=job["artifact_id"], error_code=getattr(exc, "code", "internal_error"))
            return self.service.get_job(job["id"])

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception as exc:
                structured_log("worker_loop_error", error=type(exc).__name__)
            self._stop.wait(self.poll_interval)

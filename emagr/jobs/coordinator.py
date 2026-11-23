"""Job coordination: lease-backed claiming of queued work."""
from __future__ import annotations

from ..core.errors import JobConflict


class JobCoordinator:
    def __init__(self, service, cfg):
        self.service = service
        self.cfg = cfg

    def claim_next(self, owner: str, limit: int = 500) -> dict | None:
        for job in self.service.list_jobs(limit):
            if job["status"] not in ("queued", "retry"):
                continue
            # agent_task jobs must be claimed by an assigned external agent.
            if job.get("execution_type") != "provider_edit":
                continue
            if job["attempt"] >= job["max_attempts"] and job["status"] == "retry":
                continue
            try:
                return self.service.claim_job(job["id"], owner)
            except JobConflict:
                continue
        return None

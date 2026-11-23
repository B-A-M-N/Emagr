"""Revision lineage helpers. No file or database access — pure domain rules."""
from __future__ import annotations

from .errors import InvalidRequest

ALLOWED_TRANSITIONS = {
    "preview": {"candidate", "rejected"},
    "candidate": {"accepted", "rejected"},
    "accepted": set(),       # acceptance is never mutated; restore creates a new revision
    "rejected": set(),
}


def check_transition(current: str, target: str) -> None:
    if target not in ALLOWED_TRANSITIONS.get(current, set()):
        raise InvalidRequest(f"invalid revision transition {current} -> {target}",
                             details={"from": current, "to": target})


def next_number(existing: list[int]) -> int:
    return max(existing, default=0) + 1

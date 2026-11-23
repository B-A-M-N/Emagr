"""Typed errors with stable machine-readable codes."""
from __future__ import annotations


class EmagrError(Exception):
    code = "internal_error"
    status = 500

    def __init__(self, message: str, *, status: int | None = None, details: dict | None = None):
        super().__init__(message)
        if status is not None:
            self.status = status
        self.details = details or {}

    def as_dict(self) -> dict:
        result = {"error": str(self), "code": self.code}
        if self.details:
            result["details"] = self.details
        return result


class InvalidRequest(EmagrError):
    code = "invalid_request"
    status = 400


class UnsupportedMediaType(EmagrError):
    code = "unsupported_media_type"
    status = 415


class NotFound(EmagrError):
    code = "not_found"
    status = 404


class RevisionConflict(EmagrError):
    code = "revision_conflict"
    status = 409


class JobConflict(EmagrError):
    code = "job_conflict"
    status = 409


class LeaseExpired(EmagrError):
    code = "lease_expired"
    status = 409


class AuthenticationError(EmagrError):
    code = "authentication_failed"
    status = 401


class AuthorizationError(EmagrError):
    code = "authorization_failed"
    status = 403


class ProviderUnavailable(EmagrError):
    code = "provider_unavailable"
    status = 503


class ProviderTimeout(EmagrError):
    code = "provider_timeout"
    status = 504


class RateLimited(EmagrError):
    code = "rate_limited"
    status = 429


class InvalidGeneratedOutput(EmagrError):
    code = "invalid_generated_output"
    status = 502


class StorageFailure(EmagrError):
    code = "storage_failure"
    status = 500

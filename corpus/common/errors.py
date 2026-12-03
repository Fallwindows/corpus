"""Error codes shared by all modules and the API (behavior.md, openapi.yaml)."""
from __future__ import annotations

from enum import StrEnum


class ErrorCode(StrEnum):
    NOT_FOUND = "NOT_FOUND"
    INVALID_STATE = "INVALID_STATE"
    LEASE_EXPIRED = "LEASE_EXPIRED"
    LEASE_MISMATCH = "LEASE_MISMATCH"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    WORKER_NOT_ALLOWED = "WORKER_NOT_ALLOWED"
    TOO_MANY_LEASES = "TOO_MANY_LEASES"
    INVALID_PAYLOAD = "INVALID_PAYLOAD"
    WRONG_SHARD = "WRONG_SHARD"      # internal only; router retries
    UNAVAILABLE = "UNAVAILABLE"      # shard/identity unreachable; client may retry same key
    CLASS_IN_USE = "CLASS_IN_USE"    # project class still named by labels (decisions.md #51)
    NOT_ENOUGH_GOLD = "NOT_ENOUGH_GOLD"  # reinstate to trial: too few unseen gold assets (decisions.md #70)


HTTP_STATUS: dict[ErrorCode, int] = {
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.INVALID_STATE: 409,
    ErrorCode.LEASE_EXPIRED: 409,
    ErrorCode.LEASE_MISMATCH: 409,
    ErrorCode.IDEMPOTENCY_CONFLICT: 409,
    ErrorCode.WORKER_NOT_ALLOWED: 403,
    ErrorCode.TOO_MANY_LEASES: 429,
    ErrorCode.INVALID_PAYLOAD: 422,
    ErrorCode.WRONG_SHARD: 503,
    ErrorCode.UNAVAILABLE: 503,
    ErrorCode.CLASS_IN_USE: 409,
    ErrorCode.NOT_ENOUGH_GOLD: 409,
}


class CorpusError(Exception):
    code: ErrorCode = ErrorCode.INVALID_STATE

    def __init__(self, message: str = "", code: ErrorCode | None = None):
        super().__init__(message or (code or self.code).value)
        if code is not None:
            self.code = code

    @property
    def http_status(self) -> int:
        return HTTP_STATUS[self.code]


class NotFound(CorpusError): code = ErrorCode.NOT_FOUND
class InvalidState(CorpusError): code = ErrorCode.INVALID_STATE
class LeaseExpired(CorpusError): code = ErrorCode.LEASE_EXPIRED
class LeaseMismatch(CorpusError): code = ErrorCode.LEASE_MISMATCH
class IdempotencyConflict(CorpusError): code = ErrorCode.IDEMPOTENCY_CONFLICT
class WorkerNotAllowed(CorpusError): code = ErrorCode.WORKER_NOT_ALLOWED
class TooManyLeases(CorpusError): code = ErrorCode.TOO_MANY_LEASES
class InvalidPayload(CorpusError): code = ErrorCode.INVALID_PAYLOAD
class WrongShard(CorpusError): code = ErrorCode.WRONG_SHARD
class Unavailable(CorpusError): code = ErrorCode.UNAVAILABLE
class ClassInUse(CorpusError): code = ErrorCode.CLASS_IN_USE
class NotEnoughGold(CorpusError): code = ErrorCode.NOT_ENOUGH_GOLD

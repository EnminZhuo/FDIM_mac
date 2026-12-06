"""Two-layer error codes, recovery policies, and credential redaction utilities."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class ExternalErrorCode(StrEnum):
    """Outer HTTP API error/status codes (contracts.md §6.1)."""

    OK = "OK"
    ACCEPTED = "ACCEPTED"
    INVALID_REQUEST = "INVALID_REQUEST"
    UNAUTHORIZED = "UNAUTHORIZED"
    FORBIDDEN = "FORBIDDEN"
    NOT_FOUND = "NOT_FOUND"
    UPSTREAM_UNAVAILABLE = "UPSTREAM_UNAVAILABLE"
    RUN_BLOCKED = "RUN_BLOCKED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class InternalErrorCode(StrEnum):
    """Inner domain error codes (contracts.md §6.2)."""

    MODEL_TRANSPORT_ERROR = "MODEL_TRANSPORT_ERROR"
    MODEL_TIMEOUT = "MODEL_TIMEOUT"
    OUTPUT_SCHEMA_INVALID = "OUTPUT_SCHEMA_INVALID"
    CONTEXT_BUDGET_EXCEEDED = "CONTEXT_BUDGET_EXCEEDED"
    DEPENDENCY_CYCLE = "DEPENDENCY_CYCLE"
    M1_NON_CONTIGUOUS_QUOTE = "M1_NON_CONTIGUOUS_QUOTE"
    M3_INVALID_REFERENCE = "M3_INVALID_REFERENCE"
    M5_INVALID_SOURCE_REFERENCE = "M5_INVALID_SOURCE_REFERENCE"
    DATA_UNAVAILABLE = "DATA_UNAVAILABLE"
    PATIENT_SCOPE_MISMATCH = "PATIENT_SCOPE_MISMATCH"
    TOOL_NOT_ALLOWED = "TOOL_NOT_ALLOWED"
    REPLAN_SYNTHESIZE_REJECTED = "REPLAN_SYNTHESIZE_REJECTED"


class RecoveryAction(StrEnum):
    """Deterministic recovery strategy per internal error code."""

    RETRY = "retry"
    REPAIR_ONCE = "repair_once"
    BLOCK = "block"
    DEGRADE = "degrade"
    REJECT_TO_EXECUTE = "reject_to_execute"


@dataclass(frozen=True, slots=True)
class ErrorPolicy:
    """Mapping from an InternalErrorCode to HTTP status, external code, and recovery action."""

    http_status: int
    external_code: ExternalErrorCode
    recovery_action: RecoveryAction
    max_attempts: int = 0


ERROR_POLICIES: dict[InternalErrorCode, ErrorPolicy] = {
    InternalErrorCode.MODEL_TRANSPORT_ERROR: ErrorPolicy(
        http_status=502,
        external_code=ExternalErrorCode.UPSTREAM_UNAVAILABLE,
        recovery_action=RecoveryAction.RETRY,
        max_attempts=2,
    ),
    InternalErrorCode.MODEL_TIMEOUT: ErrorPolicy(
        http_status=502,
        external_code=ExternalErrorCode.UPSTREAM_UNAVAILABLE,
        recovery_action=RecoveryAction.RETRY,
        max_attempts=2,
    ),
    InternalErrorCode.OUTPUT_SCHEMA_INVALID: ErrorPolicy(
        http_status=422,
        external_code=ExternalErrorCode.RUN_BLOCKED,
        recovery_action=RecoveryAction.REPAIR_ONCE,
        max_attempts=1,
    ),
    InternalErrorCode.CONTEXT_BUDGET_EXCEEDED: ErrorPolicy(
        http_status=422,
        external_code=ExternalErrorCode.RUN_BLOCKED,
        recovery_action=RecoveryAction.BLOCK,
        max_attempts=0,
    ),
    InternalErrorCode.DEPENDENCY_CYCLE: ErrorPolicy(
        http_status=422,
        external_code=ExternalErrorCode.RUN_BLOCKED,
        recovery_action=RecoveryAction.REPAIR_ONCE,
        max_attempts=1,
    ),
    InternalErrorCode.M1_NON_CONTIGUOUS_QUOTE: ErrorPolicy(
        http_status=422,
        external_code=ExternalErrorCode.RUN_BLOCKED,
        recovery_action=RecoveryAction.REPAIR_ONCE,
        max_attempts=1,
    ),
    InternalErrorCode.M3_INVALID_REFERENCE: ErrorPolicy(
        http_status=422,
        external_code=ExternalErrorCode.RUN_BLOCKED,
        recovery_action=RecoveryAction.REPAIR_ONCE,
        max_attempts=1,
    ),
    InternalErrorCode.M5_INVALID_SOURCE_REFERENCE: ErrorPolicy(
        http_status=422,
        external_code=ExternalErrorCode.RUN_BLOCKED,
        recovery_action=RecoveryAction.REPAIR_ONCE,
        max_attempts=1,
    ),
    InternalErrorCode.DATA_UNAVAILABLE: ErrorPolicy(
        http_status=503,
        external_code=ExternalErrorCode.UPSTREAM_UNAVAILABLE,
        recovery_action=RecoveryAction.DEGRADE,
        max_attempts=2,
    ),
    InternalErrorCode.PATIENT_SCOPE_MISMATCH: ErrorPolicy(
        http_status=403,
        external_code=ExternalErrorCode.FORBIDDEN,
        recovery_action=RecoveryAction.BLOCK,
        max_attempts=0,
    ),
    InternalErrorCode.TOOL_NOT_ALLOWED: ErrorPolicy(
        http_status=422,
        external_code=ExternalErrorCode.RUN_BLOCKED,
        recovery_action=RecoveryAction.BLOCK,
        max_attempts=0,
    ),
    InternalErrorCode.REPLAN_SYNTHESIZE_REJECTED: ErrorPolicy(
        http_status=422,
        external_code=ExternalErrorCode.RUN_BLOCKED,
        recovery_action=RecoveryAction.REJECT_TO_EXECUTE,
        max_attempts=0,
    ),
}

_SENSITIVE_KEY_FRAGMENTS: tuple[str, ...] = (
    "authorization",
    "token",
    "api_key",
    "api-key",
    "apikey",
    "password",
    "passwd",
    "secret",
    "cookie",
    "credential",
)
_BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]+")
_KV_SECRET_PATTERN = re.compile(
    r"(?i)\b(token|api_key|api-key|access_token|password|secret)\s*[:=]\s*[^\s,;\"']+"
)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(fragment in lowered for fragment in _SENSITIVE_KEY_FRAGMENTS)


def redact_text(text: str) -> str:
    """Redact inline Bearer tokens and key=value secrets from free-form text."""
    redacted = _BEARER_PATTERN.sub("Bearer [REDACTED]", text)
    return _KV_SECRET_PATTERN.sub(lambda m: f"{m.group(1)}=[REDACTED]", redacted)


def sanitize_sensitive_data(value: Any) -> Any:
    """Recursively redact sensitive keys and inline credentials before logging or persistence."""
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if _is_sensitive_key(key_str):
                sanitized[key_str] = "[REDACTED]"
            else:
                sanitized[key_str] = sanitize_sensitive_data(item)
        return sanitized
    if isinstance(value, list):
        return [sanitize_sensitive_data(item) for item in value]
    if isinstance(value, tuple):
        return tuple(sanitize_sensitive_data(item) for item in value)
    if isinstance(value, str):
        return redact_text(value)
    return value


def map_internal_error_to_http(code: InternalErrorCode) -> tuple[int, ExternalErrorCode]:
    """Map an internal business error code to its outer HTTP status and external code."""
    policy = ERROR_POLICIES[code]
    return policy.http_status, policy.external_code


class FDIMError(Exception):
    """Structured domain exception with built-in credential redaction."""

    def __init__(
        self,
        code: InternalErrorCode,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.safe_message = redact_text(message)
        self.details: dict[str, Any] = (
            sanitize_sensitive_data(details) if details is not None else {}
        )
        super().__init__(self.safe_message)

    @property
    def policy(self) -> ErrorPolicy:
        """Return the recovery and HTTP mapping policy for this error."""
        return ERROR_POLICIES[self.code]

    @property
    def http_status(self) -> int:
        """Return outer HTTP status code."""
        return self.policy.http_status

    @property
    def external_code(self) -> ExternalErrorCode:
        """Return outer API error code."""
        return self.policy.external_code

    def to_safe_dict(self, *, request_id: str | None = None) -> dict[str, Any]:
        """Serialize error into a credential-safe dictionary for API responses and audit logs."""
        return {
            "code": self.external_code.value,
            "internal_code": self.code.value,
            "message": self.safe_message,
            "request_id": request_id,
            "details": sanitize_sensitive_data(self.details),
        }

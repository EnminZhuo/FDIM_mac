"""T1 acceptance tests: project scaffolding, settings, and two-layer error contracts."""

from __future__ import annotations

import importlib

import pytest

from fdim.core.config import FDIMSettings, get_settings
from fdim.core.errors import (
    ERROR_POLICIES,
    ExternalErrorCode,
    FDIMError,
    InternalErrorCode,
    RecoveryAction,
    map_internal_error_to_http,
    sanitize_sensitive_data,
)


def test_four_layer_package_skeleton_imports() -> None:
    """Four-layer clean architecture packages must be importable."""
    for module_name in (
        "fdim",
        "fdim.core",
        "fdim.core.schemas",
        "fdim.domain",
        "fdim.infra",
        "fdim.infra.persistence",
        "fdim.api",
    ):
        assert importlib.import_module(module_name) is not None


def test_default_settings_match_spec() -> None:
    """Default settings must align with design.md / contracts.md / ADR-007 / ADR-009."""
    settings = FDIMSettings()
    assert settings.database_url.startswith("sqlite+aiosqlite:")
    assert settings.max_context_bytes == 120_000
    assert settings.llm_backend == "mock"
    assert settings.llm_wall_clock_timeout_seconds > 0
    assert settings.llm_max_transport_retries == 2
    assert settings.schema_max_repair_attempts == 1
    assert settings.m6_max_rounds == 3
    assert settings.m6_max_queries_per_round == 2
    assert settings.m6_top_k == 5
    assert get_settings().max_context_bytes == 120_000


def test_internal_error_codes_match_contracts_verbatim() -> None:
    """All 12 InternalErrorCode members from contracts.md §6.2 must exist and have policies."""
    expected_codes = {
        "MODEL_TRANSPORT_ERROR",
        "MODEL_TIMEOUT",
        "OUTPUT_SCHEMA_INVALID",
        "CONTEXT_BUDGET_EXCEEDED",
        "DEPENDENCY_CYCLE",
        "M1_NON_CONTIGUOUS_QUOTE",
        "M3_INVALID_REFERENCE",
        "M5_INVALID_SOURCE_REFERENCE",
        "DATA_UNAVAILABLE",
        "PATIENT_SCOPE_MISMATCH",
        "TOOL_NOT_ALLOWED",
        "REPLAN_SYNTHESIZE_REJECTED",
    }
    actual_codes = {code.value for code in InternalErrorCode}
    assert actual_codes == expected_codes
    assert set(ERROR_POLICIES.keys()) == set(InternalErrorCode)


@pytest.mark.parametrize(
    ("internal_code", "expected_status", "expected_external", "expected_action"),
    [
        (
            InternalErrorCode.MODEL_TRANSPORT_ERROR,
            502,
            ExternalErrorCode.UPSTREAM_UNAVAILABLE,
            RecoveryAction.RETRY,
        ),
        (
            InternalErrorCode.MODEL_TIMEOUT,
            502,
            ExternalErrorCode.UPSTREAM_UNAVAILABLE,
            RecoveryAction.RETRY,
        ),
        (
            InternalErrorCode.OUTPUT_SCHEMA_INVALID,
            422,
            ExternalErrorCode.RUN_BLOCKED,
            RecoveryAction.REPAIR_ONCE,
        ),
        (
            InternalErrorCode.CONTEXT_BUDGET_EXCEEDED,
            422,
            ExternalErrorCode.RUN_BLOCKED,
            RecoveryAction.BLOCK,
        ),
        (
            InternalErrorCode.DEPENDENCY_CYCLE,
            422,
            ExternalErrorCode.RUN_BLOCKED,
            RecoveryAction.REPAIR_ONCE,
        ),
        (
            InternalErrorCode.M1_NON_CONTIGUOUS_QUOTE,
            422,
            ExternalErrorCode.RUN_BLOCKED,
            RecoveryAction.REPAIR_ONCE,
        ),
        (
            InternalErrorCode.M3_INVALID_REFERENCE,
            422,
            ExternalErrorCode.RUN_BLOCKED,
            RecoveryAction.REPAIR_ONCE,
        ),
        (
            InternalErrorCode.M5_INVALID_SOURCE_REFERENCE,
            422,
            ExternalErrorCode.RUN_BLOCKED,
            RecoveryAction.REPAIR_ONCE,
        ),
        (
            InternalErrorCode.DATA_UNAVAILABLE,
            503,
            ExternalErrorCode.UPSTREAM_UNAVAILABLE,
            RecoveryAction.DEGRADE,
        ),
        (
            InternalErrorCode.PATIENT_SCOPE_MISMATCH,
            403,
            ExternalErrorCode.FORBIDDEN,
            RecoveryAction.BLOCK,
        ),
        (
            InternalErrorCode.TOOL_NOT_ALLOWED,
            422,
            ExternalErrorCode.RUN_BLOCKED,
            RecoveryAction.BLOCK,
        ),
        (
            InternalErrorCode.REPLAN_SYNTHESIZE_REJECTED,
            422,
            ExternalErrorCode.RUN_BLOCKED,
            RecoveryAction.REJECT_TO_EXECUTE,
        ),
    ],
)
def test_error_mapping_and_recovery_policies(
    internal_code: InternalErrorCode,
    expected_status: int,
    expected_external: ExternalErrorCode,
    expected_action: RecoveryAction,
) -> None:
    """Each internal error code maps deterministically to HTTP status, external code, and policy."""
    http_status, external_code = map_internal_error_to_http(internal_code)
    policy = ERROR_POLICIES[internal_code]
    assert http_status == expected_status
    assert external_code == expected_external
    assert policy.recovery_action == expected_action


def test_error_serialization_redacts_credentials_and_tokens() -> None:
    """Serialized errors must never leak raw Authorization headers, Bearer tokens, or API keys."""
    secret_token = "eyJhbGciOiJIUzI1NiJ9.super_secret_payload"
    api_key = "sk-live-secret-99999"

    err = FDIMError(
        code=InternalErrorCode.PATIENT_SCOPE_MISMATCH,
        message=f"Rejected request with Bearer {secret_token} and token={api_key}",
        details={
            "Authorization": f"Bearer {secret_token}",
            "nested": {
                "x-api-key": api_key,
                "access_token": secret_token,
                "safe_field": "PAT-001",
            },
            "patient_id": "PAT-001",
        },
    )

    payload = err.to_safe_dict(request_id="req-001")
    serialized = str(payload)
    assert secret_token not in serialized
    assert api_key not in serialized
    assert payload["request_id"] == "req-001"
    assert payload["code"] == ExternalErrorCode.FORBIDDEN.value
    assert payload["internal_code"] == InternalErrorCode.PATIENT_SCOPE_MISMATCH.value
    assert payload["details"]["patient_id"] == "PAT-001"
    assert payload["details"]["nested"]["safe_field"] == "PAT-001"
    assert payload["details"]["Authorization"] == "[REDACTED]"
    assert payload["details"]["nested"]["x-api-key"] == "[REDACTED]"


def test_sanitize_sensitive_data_handles_lists_and_headers() -> None:
    """Sanitizer recursively redacts dicts, lists, and inline Bearer tokens."""
    raw = [
        {"authorization": "Bearer abc.def.ghi", "ok": 1},
        "Header Authorization: Bearer xyz123456789",
    ]
    cleaned = sanitize_sensitive_data(raw)
    assert "abc.def.ghi" not in str(cleaned)
    assert "xyz123456789" not in str(cleaned)
    assert cleaned[0]["ok"] == 1

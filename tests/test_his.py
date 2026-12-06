"""T3 acceptance tests: 4 seed cases, simulated upstream HIS client, and 3-layer checkpoints."""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from fdim.core.config import PROJECT_ROOT
from fdim.core.errors import ExternalErrorCode, FDIMError, InternalErrorCode
from fdim.core.schemas.api import AuthContext
from fdim.core.schemas.his import HISCategory
from fdim.domain.his import ALL_HIS_CATEGORIES, HISAuthError, HISDataFetcher
from fdim.infra.his_client import SeedMockHISClient


def _auth() -> AuthContext:
    return AuthContext(
        actor_id="DOC-THX-01",
        department_code="THORACIC_SURGERY",
        request_id="req-his-001",
    )


def _seed_client() -> SeedMockHISClient:
    return SeedMockHISClient(seed_cases_dir=PROJECT_ROOT / "data" / "seed" / "cases")


async def test_case_001_standard_single_lesion_with_latest_outpatient() -> None:
    """CASE-THX-001: all 5 categories present, including latest pre-admission outpatient record."""
    fetcher = HISDataFetcher(client=_seed_client(), retry_backoff_seconds=0.0)
    bundle = await fetcher.fetch_patient_bundle(
        patient_id="PAT-THX-001",
        encounter_id="ENC-THX-2026-001",
        auth=_auth(),
    )

    assert bundle.patient_id == "PAT-THX-001"
    assert bundle.encounter_id == "ENC-THX-2026-001"
    assert set(bundle.categories.keys()) == set(ALL_HIS_CATEGORIES)
    for cat in ALL_HIS_CATEGORIES:
        assert bundle.categories[cat].data_status == "present"

    # Deterministic SRC:{category}:{record_id} binding
    source_ids = {s.source_id for s in bundle.sources}
    assert any(sid.startswith("SRC:latest_outpatient_record:") for sid in source_ids)
    assert any(sid.startswith("SRC:clinical_documents:") for sid in source_ids)
    assert all(
        s.patient_id == "PAT-THX-001" and s.encounter_id == "ENC-THX-2026-001"
        for s in bundle.sources
    )
    # Verify negative symptom raw text is present for downstream M1 quote verification
    assert any("无胸闷、胸痛、呼吸困难" in s.raw_text for s in bundle.sources)


async def test_case_002_dual_lesion_seed_case_complete() -> None:
    """CASE-THX-002: dual-lesion case has pathology for lesion A and CT report for lesion B."""
    fetcher = HISDataFetcher(client=_seed_client(), retry_backoff_seconds=0.0)
    bundle = await fetcher.fetch_patient_bundle(
        patient_id="PAT-THX-002",
        encounter_id="ENC-THX-2026-002",
        auth=_auth(),
    )

    for cat in ALL_HIS_CATEGORIES:
        assert bundle.categories[cat].data_status == "present"

    combined_text = "\n".join(s.raw_text for s in bundle.sources)
    assert "病理" in combined_text
    assert "纵隔" in combined_text


async def test_case_003_marks_completed_empty_outpatient_as_absent() -> None:
    """CASE-THX-003: HTTP 200 + query_status=completed + records=[] must be marked absent."""
    fetcher = HISDataFetcher(client=_seed_client(), retry_backoff_seconds=0.0)
    bundle = await fetcher.fetch_patient_bundle(
        patient_id="PAT-THX-003",
        encounter_id="ENC-THX-2026-003",
        auth=_auth(),
    )

    assert bundle.categories["latest_outpatient_record"].data_status == "absent"
    assert bundle.categories["latest_outpatient_record"].error_code is None
    assert bundle.categories["patient_demographics"].data_status == "present"
    assert bundle.categories["encounter_info"].data_status == "present"


async def test_case_004_marks_upstream_business_failure_as_unknown_never_absent() -> None:
    """CASE-THX-004: HTTP 200 + query_status=failed must be marked unknown with DATA_UNAVAILABLE."""
    fetcher = HISDataFetcher(client=_seed_client(), retry_backoff_seconds=0.0)
    bundle = await fetcher.fetch_patient_bundle(
        patient_id="PAT-THX-004",
        encounter_id="ENC-THX-2026-004",
        auth=_auth(),
    )

    structured = bundle.categories["structured_clinical_data"]
    assert structured.data_status == "unknown"
    assert structured.error_code == InternalErrorCode.DATA_UNAVAILABLE.value
    assert bundle.categories["clinical_documents"].data_status == "present"


async def test_malformed_record_schema_marked_unknown() -> None:
    """Layer 2 schema violation inside HTTP 200 completed envelope must mark category unknown."""
    client = _seed_client()
    client.inject_override(
        "clinical_documents",
        (
            200,
            {
                "request_id": "req-bad-schema",
                "patient_id": "PAT-THX-001",
                "encounter_id": "ENC-THX-2026-001",
                "category": "clinical_documents",
                "query_status": "completed",
                "error_code": None,
                "error_message": None,
                "fetched_at": datetime(2026, 12, 6, 10, 0, tzinfo=UTC).isoformat(),
                "records": [
                    {
                        "record_id": "DOC-BAD",
                        "patient_id": "PAT-THX-001",
                        "encounter_id": "ENC-THX-2026-001",
                        "doc_type": "invalid_doc_type",
                        "title": "坏结构文书",
                    }
                ],
            },
        ),
    )

    fetcher = HISDataFetcher(client=client, retry_backoff_seconds=0.0)
    bundle = await fetcher.fetch_patient_bundle(
        patient_id="PAT-THX-001",
        encounter_id="ENC-THX-2026-001",
        auth=_auth(),
    )
    docs = bundle.categories["clinical_documents"]
    assert docs.data_status == "unknown"
    assert docs.error_code == InternalErrorCode.OUTPUT_SCHEMA_INVALID.value


async def test_transport_retry_recovers_then_exhausted_marks_unknown() -> None:
    """Transient HTTP 503 retries and recovers; exhausted retries mark unknown."""

    class FlakyHISClient:
        def __init__(self, base: SeedMockHISClient, fail_times: dict[HISCategory, int]) -> None:
            self.base = base
            self.fail_times = dict(fail_times)
            self.calls: dict[HISCategory, int] = {}

        async def fetch_category(
            self,
            *,
            category: HISCategory,
            patient_id: str,
            encounter_id: str,
            auth: AuthContext,
        ) -> tuple[int, dict[str, Any]]:
            self.calls[category] = self.calls.get(category, 0) + 1
            remaining = self.fail_times.get(category, 0)
            if remaining > 0:
                self.fail_times[category] = remaining - 1
                return 503, {"error": "upstream overloaded"}
            return await self.base.fetch_category(
                category=category,
                patient_id=patient_id,
                encounter_id=encounter_id,
                auth=auth,
            )

    flaky = FlakyHISClient(
        _seed_client(),
        fail_times={"structured_clinical_data": 1, "latest_outpatient_record": 5},
    )
    fetcher = HISDataFetcher(client=flaky, max_transport_retries=2, retry_backoff_seconds=0.0)
    bundle = await fetcher.fetch_patient_bundle(
        patient_id="PAT-THX-001",
        encounter_id="ENC-THX-2026-001",
        auth=_auth(),
    )

    assert bundle.categories["structured_clinical_data"].data_status == "present"
    assert flaky.calls["structured_clinical_data"] == 2
    assert bundle.categories["latest_outpatient_record"].data_status == "unknown"
    assert (
        bundle.categories["latest_outpatient_record"].error_code
        == InternalErrorCode.DATA_UNAVAILABLE.value
    )
    assert flaky.calls["latest_outpatient_record"] == 3


async def test_patient_or_encounter_mismatch_blocks_immediately() -> None:
    """Cross-patient or wrong-encounter upstream response must raise PATIENT_SCOPE_MISMATCH."""
    client = _seed_client()
    client.inject_override(
        "clinical_documents",
        (
            200,
            {
                "request_id": "req-cross-patient",
                "patient_id": "PAT-OTHER-999",
                "encounter_id": "ENC-THX-2026-001",
                "category": "clinical_documents",
                "query_status": "completed",
                "error_code": None,
                "error_message": None,
                "fetched_at": datetime(2026, 12, 6, 10, 0, tzinfo=UTC).isoformat(),
                "records": [],
            },
        ),
    )

    fetcher = HISDataFetcher(client=client, retry_backoff_seconds=0.0)
    with pytest.raises(FDIMError) as exc_info:
        await fetcher.fetch_patient_bundle(
            patient_id="PAT-THX-001",
            encounter_id="ENC-THX-2026-001",
            auth=_auth(),
        )

    assert exc_info.value.code == InternalErrorCode.PATIENT_SCOPE_MISMATCH
    assert exc_info.value.http_status == 403


async def test_http_401_blocks_and_never_leaks_bearer_token() -> None:
    """HTTP 401 from upstream immediately blocks and redacts any raw Bearer token."""
    leaked_secret = "secret-his-token-abcdef123456"
    client = _seed_client()
    client.inject_override(
        "patient_demographics",
        (
            401,
            {
                "error": f"Invalid Authorization Bearer {leaked_secret}",
                "Authorization": f"Bearer {leaked_secret}",
            },
        ),
    )

    fetcher = HISDataFetcher(client=client, retry_backoff_seconds=0.0)
    with pytest.raises(HISAuthError) as exc_info:
        await fetcher.fetch_patient_bundle(
            patient_id="PAT-THX-001",
            encounter_id="ENC-THX-2026-001",
            auth=_auth(),
        )

    err = exc_info.value
    assert err.http_status == 401
    assert err.external_code == ExternalErrorCode.UNAUTHORIZED
    assert leaked_secret not in str(err)
    assert leaked_secret not in str(err.to_safe_dict(request_id="req-401"))


def test_domain_his_has_zero_infra_or_framework_imports() -> None:
    """domain/his.py must depend strictly on core/ (ADR-002)."""
    his_file = Path(__file__).resolve().parents[1] / "src" / "fdim" / "domain" / "his.py"
    tree = ast.parse(his_file.read_text(encoding="utf-8"))
    forbidden_roots = {"fastapi", "sqlalchemy", "httpx", "uvicorn"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden_roots
                assert not alias.name.startswith("fdim.infra")
                assert not alias.name.startswith("fdim.api")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in forbidden_roots
            assert not node.module.startswith("fdim.infra")
            assert not node.module.startswith("fdim.api")

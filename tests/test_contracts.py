"""T2 acceptance tests: Pydantic v2 data contracts and 5 abstract protocols."""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path
from typing import get_args

import pytest
from pydantic import ValidationError

from fdim.core.errors import ExternalErrorCode
from fdim.core.protocols import (
    Embedder,
    HISUpstreamClient,
    LLMCallResult,
    LLMClient,
    Reranker,
    TraceRecorder,
)
from fdim.core.schemas.api import (
    ApiResponse,
    AuthContext,
    CreateDiagnosticRunRequest,
    DiagnosticRunDetailResponse,
    SSEEvent,
    SSEEventType,
    UsageRecord,
)
from fdim.core.schemas.facts import (
    Assertion,
    ClinicalFact,
    ClinicalFactBundle,
    CompactFactCandidate,
    EncounterSummary,
    ExtractionPath,
    FactType,
    M1ProcessingSummary,
    PatientProfile,
    Temporality,
)
from fdim.core.schemas.his import (
    DataStatus,
    HISCategory,
    HISCategoryResult,
    LatestOutpatientRecord,
    PatientDataBundle,
    SourceRecord,
    StructuredClinicalRecord,
    UpstreamHISEnvelope,
)
from fdim.core.schemas.workflow import (
    DiagnosticDraft,
    DiagnosticReferenceItem,
    DraftProblemItem,
    DraftSourceItem,
    EvidenceClaimItem,
    HarnessContextPacket,
    M3Output,
    M6EvidenceChunk,
    M6Output,
    M7Output,
    MissingInfoItem,
    PlanOutput,
    PlanTask,
    ProblemItem,
    ReplanDecision,
)


def _now() -> datetime:
    return datetime(2026, 12, 6, 10, 0, tzinfo=UTC)


def test_his_literals_and_envelope_encounter_rule() -> None:
    """HIS categories, statuses, and encounter_id rules must match contracts.md §1."""
    assert set(get_args(HISCategory)) == {
        "patient_demographics",
        "encounter_info",
        "structured_clinical_data",
        "clinical_documents",
        "latest_outpatient_record",
    }
    assert set(get_args(DataStatus)) == {"present", "absent", "unknown"}

    # Category 1 allows encounter_id=None
    demo_env = UpstreamHISEnvelope(
        request_id="req-1",
        patient_id="PAT-001",
        encounter_id=None,
        category="patient_demographics",
        query_status="completed",
        fetched_at=_now(),
        records=[],
    )
    assert demo_env.encounter_id is None

    # Categories 2..5 require non-null encounter_id
    with pytest.raises(ValidationError):
        UpstreamHISEnvelope(
            request_id="req-2",
            patient_id="PAT-001",
            encounter_id=None,
            category="latest_outpatient_record",
            query_status="completed",
            fetched_at=_now(),
            records=[],
        )

    # Extra unknown fields must be rejected
    with pytest.raises(ValidationError):
        LatestOutpatientRecord(
            record_id="OP-01",
            patient_id="PAT-001",
            encounter_id="ENC-001",
            outpatient_visit_id="OV-01",
            visit_time=_now(),
            department="thoracic_surgery",
            unexpected_field="nope",  # type: ignore[call-arg]
        )


def test_m1_fact_literals_and_bundle_top_level_fields() -> None:
    """M1 v2 freezes 10 FactType, 4 Assertion, 3 Temporality, and 5 top-level bundle fields."""
    assert set(get_args(FactType)) == {
        "symptom",
        "sign",
        "diagnosis",
        "lab_result",
        "imaging_finding",
        "pathology_finding",
        "procedure",
        "medication",
        "medical_history",
        "risk_factor",
    }
    assert set(get_args(Assertion)) == {"positive", "negative", "suspected", "unknown"}
    assert set(get_args(Temporality)) == {"current", "historical", "unknown"}
    assert set(get_args(ExtractionPath)) == {"code_mapped", "llm_extracted"}

    source = SourceRecord(
        source_id="SRC:clinical_documents:DOC-01",
        category="clinical_documents",
        record_id="DOC-01",
        patient_id="PAT-001",
        encounter_id="ENC-001",
        title="入院记录",
        raw_text="无胸闷、胸痛、呼吸困难。",
        event_time=_now(),
        recorded_at=_now(),
    )
    fact = ClinicalFact(
        fact_id="FACT-0001",
        patient_id="PAT-001",
        encounter_id="ENC-001",
        fact_type="symptom",
        name="胸痛",
        assertion="negative",
        temporality="current",
        event_time=_now(),
        recorded_at=_now(),
        source_id=source.source_id,
        quote="无胸闷、胸痛、呼吸困难",
        extraction_path="llm_extracted",
    )
    bundle = ClinicalFactBundle(
        patient_profile=PatientProfile(patient_id="PAT-001", sex="M", age_years=62),
        encounters=[
            EncounterSummary(
                encounter_id="ENC-001",
                encounter_kind="inpatient_current",
                department="thoracic_surgery",
                timestamp=_now(),
            )
        ],
        facts=[fact],
        sources=[source],
        processing=M1ProcessingSummary(llm_extracted_count=1),
    )
    assert set(bundle.model_dump().keys()) == {
        "patient_profile",
        "encounters",
        "facts",
        "sources",
        "processing",
    }

    # Invalid FactType must fail validation
    with pytest.raises(ValidationError):
        CompactFactCandidate(
            fact_type="invalid_type",  # type: ignore[arg-type]
            name="胸痛",
            assertion="negative",
            temporality="current",
            quote="无胸痛",
        )


def test_workflow_contracts_and_whitelist_guards() -> None:
    """PER, M3, M6, M7, and Harness contracts enforce enum & consistency rules."""
    # Tool whitelist rejects unknown tools
    with pytest.raises(ValidationError):
        PlanTask(
            task_id="TASK-01",
            problem_id="PROB-01",
            title="Illegal shell",
            tool_type="SHELL",  # type: ignore[arg-type]
        )

    plan = PlanOutput(
        plan_revision=1,
        problem_set=[
            ProblemItem(
                problem_id="PROB-01",
                title="右肺结节评估",
                description="评估右肺上叶结节性质",
                priority="high",
                related_fact_ids=["FACT-0001"],
                matched_card_ids=["THX-PC-001"],
            )
        ],
        tasks=[
            PlanTask(
                task_id="TASK-01",
                problem_id="PROB-01",
                title="评估病灶A",
                tool_type="M3",
                problem_card_ids=["THX-PC-001"],
                fact_ids=["FACT-0001"],
            )
        ],
    )
    assert plan.plan_revision == 1

    replan = ReplanDecision(decision="continue", reason="All dependencies satisfied.")
    assert replan.decision == "continue"

    m3 = M3Output(
        task_id="TASK-01",
        problem_id="PROB-01",
        assessment="高度怀疑恶性结节。",
        supporting_refs=["SRC:clinical_documents:DOC-01"],
    )
    assert m3.needs_rag is False

    chunk = M6EvidenceChunk(
        evidence_id="EVD:NCCN-NSCLC:C01",
        doc_id="NCCN-NSCLC",
        doc_title="NSCLC Guideline",
        section="Staging",
        content="PET-CT recommended for solid nodules > 8mm.",
        score=0.92,
    )
    # M6Output enforces evidence_ids matches evidence_chunks and 1 <= rounds_used <= 3
    m6 = M6Output(
        task_id="TASK-02",
        queries_executed=["肺结节分期指南"],
        rounds_used=1,
        exit_reason="sufficient",
        answer="建议完善分期检查。",
        evidence_chunks=[chunk],
        evidence_ids=["EVD:NCCN-NSCLC:C01"],
        applicability_notes="适用于实性结节 > 8mm 患者。",
    )
    assert m6.evidence_ids == [chunk.evidence_id]

    with pytest.raises(ValidationError):
        M6Output(
            task_id="TASK-02",
            queries_executed=["q1"],
            rounds_used=4,  # exceeds max 3
            exit_reason="max_rounds",
            answer="...",
            evidence_chunks=[],
            evidence_ids=[],
            applicability_notes="",
        )

    with pytest.raises(ValidationError):
        M6Output(
            task_id="TASK-02",
            queries_executed=["q1"],
            rounds_used=1,
            exit_reason="sufficient",
            answer="...",
            evidence_chunks=[chunk],
            evidence_ids=["EVD:WRONG:ID"],  # mismatch with evidence_chunks
            applicability_notes="",
        )

    m7 = M7Output(task_id="TASK-03", message="Reserved imaging stub")
    assert m7.status == "not_implemented_stub"
    assert m7.findings == []

    packet = HarnessContextPacket(
        sections={
            "instructions": "sys",
            "problem_and_patient": "patient",
            "procedures": "card",
            "output_schema": "schema",
            "examples": "ex",
        },
        max_bytes=120_000,
        original_bytes=50,
        final_bytes=50,
        trimmed_steps=[],
        skills_version_hash="abc123",
    )
    assert packet.final_bytes <= packet.max_bytes


def test_seven_section_diagnostic_draft_rejects_missing_section() -> None:
    """M5 DiagnosticDraft requires all 7 fixed sections; omitting any one must fail."""
    full_payload = {
        "summary": "62岁男性，右肺结节合并纵隔占位。",
        "main_problems": [
            DraftProblemItem(
                problem_id="PROB-01",
                title="右肺结节",
                status_summary="待进一步分期",
                ref_ids=["SRC:clinical_documents:DOC-01"],
            )
        ],
        "diagnostic_references": [
            DiagnosticReferenceItem(
                diagnosis_name="原发性肺癌待排",
                likelihood="primary",
                rationale="结合影像及病史",
                ref_ids=["SRC:clinical_documents:DOC-01"],
            )
        ],
        "supporting_evidence": [
            EvidenceClaimItem(
                claim="胸部CT提示毛刺征",
                ref_ids=["SRC:clinical_documents:DOC-01"],
            )
        ],
        "contradicting_evidence": [],
        "missing_information": [
            MissingInfoItem(
                item="最近一次门诊记录",
                reason="data_absent",
                details="上游查询完成且确认无记录",
            )
        ],
        "sources": [
            DraftSourceItem(
                ref_id="SRC:clinical_documents:DOC-01",
                source_type="patient_record",
                title="入院记录",
                excerpt="右肺上叶结节",
            )
        ],
    }

    draft = DiagnosticDraft(**full_payload)
    assert draft.summary.startswith("62岁")
    assert len(DiagnosticDraft.model_fields) == 7

    for section in (
        "summary",
        "main_problems",
        "diagnostic_references",
        "supporting_evidence",
        "contradicting_evidence",
        "missing_information",
        "sources",
    ):
        incomplete = {k: v for k, v in full_payload.items() if k != section}
        with pytest.raises(ValidationError):
            DiagnosticDraft(**incomplete)  # type: ignore[arg-type]


def test_api_contracts_and_token_nullability() -> None:
    """API envelopes, SSE events, AuthContext, and UsageRecord enforce contracts.md §5 & §7."""
    auth = AuthContext(
        actor_id="DOC-1001",
        department_code="THORACIC_SURGERY",
        request_id="req-123",
    )
    assert auth.actor_id == "DOC-1001"

    req = CreateDiagnosticRunRequest(patient_id="PAT-001", encounter_id="ENC-001")
    assert req.department == "thoracic_surgery"

    detail = DiagnosticRunDetailResponse(
        run_id="RUN-001",
        patient_id="PAT-001",
        encounter_id="ENC-001",
        status="running",
        category_statuses={"patient_demographics": "present"},
    )
    assert detail.draft is None

    resp = ApiResponse[DiagnosticRunDetailResponse](
        code=ExternalErrorCode.OK,
        message="success",
        request_id="req-123",
        data=detail,
    )
    assert resp.code == ExternalErrorCode.OK

    assert set(get_args(SSEEventType)) == {
        "run_queued",
        "his_fetched",
        "m1_completed",
        "plan_created",
        "task_started",
        "task_completed",
        "replan_decided",
        "draft_published",
        "run_failed",
    }
    sse = SSEEvent(
        run_id="RUN-001",
        event_type="draft_published",
        timestamp=_now(),
        payload={"draft_ready": True},
    )
    assert sse.event_type == "draft_published"

    usage = UsageRecord(
        usage_id="USG-01",
        run_id="RUN-001",
        step_execution_id="STEP-01",
        attempt_no=1,
        provider="mock",
        model_name="mock-model",
        latency_ms=42,
        status="succeeded",
        created_at=_now(),
    )
    assert usage.prompt_tokens is None
    assert usage.completion_tokens is None
    assert usage.total_tokens is None


def test_protocols_and_llm_call_result_defaults() -> None:
    """LLMCallResult keeps missing tokens as None (never 0) and protocols are importable."""
    result = LLMCallResult[M7Output](
        parsed=M7Output(task_id="TASK-1", message="ok"),
        provider="mock",
        model_name="mock-v1",
        latency_ms=12,
    )
    assert result.prompt_tokens is None
    assert result.completion_tokens is None
    assert result.total_tokens is None

    # Validate protocols exist and are Protocol subclasses
    for proto in (LLMClient, Embedder, Reranker, HISUpstreamClient, TraceRecorder):
        assert getattr(proto, "_is_protocol", False) is True


def test_his_bundle_and_structured_record_extra_forbid() -> None:
    """PatientDataBundle and StructuredClinicalRecord reject unknown keys."""
    rec = StructuredClinicalRecord(
        record_id="LAB-01",
        patient_id="PAT-001",
        encounter_id="ENC-001",
        subtype="lab",
        item_name="CEA",
        recorded_at=_now(),
        value="8.5",
        unit="ng/mL",
        reference_range="0-5.0",
        abnormal_flag="H",
    )
    assert rec.abnormal_flag == "H"

    bundle = PatientDataBundle(
        patient_id="PAT-001",
        encounter_id="ENC-001",
        fetched_at=_now(),
        categories={
            "structured_clinical_data": HISCategoryResult(
                category="structured_clinical_data",
                data_status="present",
                records=[rec.model_dump()],
            )
        },
        sources=[],
    )
    assert bundle.categories["structured_clinical_data"].data_status == "present"

    with pytest.raises(ValidationError):
        StructuredClinicalRecord(
            record_id="LAB-02",
            patient_id="PAT-001",
            encounter_id="ENC-001",
            subtype="lab",
            item_name="CEA",
            recorded_at=_now(),
            bogus=123,  # type: ignore[call-arg]
        )


def test_core_layer_has_zero_external_framework_imports() -> None:
    """Layer 1 (core/) must never import fastapi, sqlalchemy, httpx, or langgraph."""
    forbidden = {"fastapi", "sqlalchemy", "httpx", "langgraph", "uvicorn"}
    core_dir = Path(__file__).resolve().parents[1] / "src" / "fdim" / "core"

    for py_file in core_dir.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in forbidden, f"{py_file} imports forbidden module {top}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top not in forbidden, f"{py_file} imports forbidden module {top}"

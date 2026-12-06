"""T9 acceptance tests: M3 ref guard, M5 allowed_refs publish gate (NCI-TET), and M7 stub."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from fdim.core.config import PROJECT_ROOT
from fdim.core.errors import FDIMError, InternalErrorCode
from fdim.core.schemas.facts import ClinicalFact
from fdim.core.schemas.his import SourceRecord
from fdim.core.schemas.workflow import (
    DiagnosticDraft,
    DiagnosticReferenceItem,
    DraftProblemItem,
    DraftSourceItem,
    EvidenceClaimItem,
    M3Input,
    M3Output,
    M6EvidenceChunk,
    M7Input,
    MissingInfoItem,
    ProblemItem,
)
from fdim.domain.harness import ContextHarness
from fdim.domain.m3 import M3DiagnosticAnalyzer
from fdim.domain.m5 import M5DraftSynthesizer, build_allowed_refs
from fdim.domain.m7_stub import M7ImagingStub
from fdim.domain.skills import SkillsRegistry
from fdim.infra.llm import DeterministicMockLLM


def _harness() -> ContextHarness:
    return ContextHarness(skills=SkillsRegistry(PROJECT_ROOT / "skills"))


def _sample_source_and_fact() -> tuple[SourceRecord, ClinicalFact]:
    now = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)
    src = SourceRecord(
        source_id="SRC:clinical_documents:DOC-001",
        category="clinical_documents",
        record_id="DOC-001",
        patient_id="PAT-1",
        encounter_id="ENC-1",
        title="入院记录",
        raw_text="右肺上叶结节18mm。",
        event_time=now,
        recorded_at=now,
    )
    fact = ClinicalFact(
        fact_id="FACT-0001",
        patient_id="PAT-1",
        encounter_id="ENC-1",
        fact_type="imaging_finding",
        name="右肺上叶结节",
        value="18mm",
        assertion="positive",
        temporality="current",
        event_time=now,
        recorded_at=now,
        source_id=src.source_id,
        quote="右肺上叶结节18mm",
        extraction_path="llm_extracted",
    )
    return src, fact


def _make_draft(cited_ref: str) -> DiagnosticDraft:
    return DiagnosticDraft(
        summary="临床诊断辅助草稿摘要。",
        main_problems=[
            DraftProblemItem(
                problem_id="PROB-01",
                title="肺结节评估",
                status_summary="待进一步分期",
                ref_ids=[cited_ref],
            )
        ],
        diagnostic_references=[
            DiagnosticReferenceItem(
                diagnosis_name="周围型肺癌待排",
                likelihood="primary",
                rationale="结合影像所见",
                ref_ids=[cited_ref],
            )
        ],
        supporting_evidence=[EvidenceClaimItem(claim="结节18mm", ref_ids=[cited_ref])],
        contradicting_evidence=[],
        missing_information=[
            MissingInfoItem(item="病理", reason="clinical_followup", details="待穿刺")
        ],
        sources=[
            DraftSourceItem(
                ref_id=cited_ref,
                source_type="patient_record",
                title="来源",
                excerpt="摘录",
            )
        ],
    )


async def test_m3_repairs_invalid_reference_once_and_blocks_persistent_violation() -> None:
    """M3 blocks out-of-scope reference (e.g., THX-PC-001) with 1x repair chance."""
    src, fact = _sample_source_and_fact()
    m3_in = M3Input(
        task_id="TASK-01",
        problem=ProblemItem(
            problem_id="PROB-01",
            title="肺结节评估",
            description="评估右肺结节",
        ),
        facts=[fact],
    )

    # Path 1: First call cites problem card ID -> repair succeeds
    llm_ok = DeterministicMockLLM()
    llm_ok.inject_response(
        "m3_analyze",
        M3Output(
            task_id="TASK-01",
            problem_id="PROB-01",
            assessment="初版越界引用",
            supporting_refs=["THX-PC-001"],
        ),
    )
    llm_ok.inject_response(
        "m3_analyze_repair",
        M3Output(
            task_id="TASK-01",
            problem_id="PROB-01",
            assessment="修复后合规引用",
            supporting_refs=[src.source_id],
        ),
    )
    res = await M3DiagnosticAnalyzer(llm=llm_ok, harness=_harness()).analyze(m3_in)
    assert res.validation_results["repaired"] is True
    assert res.output.supporting_refs == [src.source_id]

    # Path 2: Both initial and repair cite invalid ref -> raises M3_INVALID_REFERENCE
    llm_bad = DeterministicMockLLM()
    bad_out = M3Output(
        task_id="TASK-01",
        problem_id="PROB-01",
        assessment="持续越界",
        supporting_refs=["NCI-TET"],
    )
    llm_bad.inject_response("m3_analyze", bad_out)
    llm_bad.inject_response("m3_analyze_repair", bad_out)
    with pytest.raises(FDIMError) as exc_info:
        await M3DiagnosticAnalyzer(llm=llm_bad, harness=_harness()).analyze(m3_in)
    assert exc_info.value.code == InternalErrorCode.M3_INVALID_REFERENCE


async def test_m5_blocks_problem_card_id_or_nci_tet_and_surfaces_unknown_status() -> None:
    """M5 allowed_refs hard gate intercepts NCI-TET / THX-PC-001; surfaces unknown/absent."""
    src, fact = _sample_source_and_fact()
    evd = M6EvidenceChunk(
        evidence_id="EVD:NCCN-NSCLC:C01",
        doc_id="NCCN-NSCLC",
        doc_title="NSCLC",
        section="Staging",
        content="实性结节>8mm建议分期评估",
        score=0.9,
    )
    allowed = build_allowed_refs([src], [evd])
    assert allowed == {src.source_id, evd.evidence_id}
    assert "THX-PC-001" not in allowed
    assert "NCI-TET" not in allowed

    # Path 1: M5 first cites NCI-TET -> repair fixes to SRC:... -> succeeds + injects unknown info
    llm_repair = DeterministicMockLLM()
    llm_repair.inject_response("m5_synthesize", _make_draft("NCI-TET"))
    llm_repair.inject_response("m5_synthesize_repair", _make_draft(src.source_id))
    synth = M5DraftSynthesizer(llm=llm_repair, harness=_harness())
    res = await synth.synthesize(
        patient_id="PAT-1",
        encounter_id="ENC-1",
        department="thoracic_surgery",
        facts=[fact],
        sources=[src],
        task_outputs={},
        m6_evidences=[evd],
        category_statuses={
            "structured_clinical_data": "unknown",
            "latest_outpatient_record": "absent",
        },
        unresolved_gaps=["罕见突变指南未覆盖"],
    )
    assert res.validation_results["repaired"] is True
    reasons = {m.reason for m in res.draft.missing_information}
    assert {"data_unknown", "data_absent", "evidence_gap"}.issubset(reasons)

    # Path 2: Persistent THX-PC-001 after repair -> blocks draft publication
    llm_block = DeterministicMockLLM()
    llm_block.inject_response("m5_synthesize", _make_draft("THX-PC-001"))
    llm_block.inject_response("m5_synthesize_repair", _make_draft("THX-PC-001"))
    with pytest.raises(FDIMError) as exc_info:
        await M5DraftSynthesizer(llm=llm_block, harness=_harness()).synthesize(
            patient_id="PAT-1",
            encounter_id="ENC-1",
            department="thoracic_surgery",
            facts=[fact],
            sources=[src],
            task_outputs={},
            m6_evidences=[evd],
            category_statuses={},
            unresolved_gaps=[],
        )
    assert exc_info.value.code == InternalErrorCode.M5_INVALID_SOURCE_REFERENCE
    assert "THX-PC-001" in exc_info.value.details["invalid_refs"]


def test_m7_stub_returns_reserved_contract_without_fabricating_findings() -> None:
    """M7 imaging stub obeys contract cleanly without inventing imaging findings."""
    out = M7ImagingStub().run(
        M7Input(
            task_id="TASK-M7",
            patient_id="PAT-1",
            encounter_id="ENC-1",
            study_ref="DICOM-001",
            clinical_question="评估纵隔血管受侵",
        )
    )
    assert out.status == "not_implemented_stub"
    assert out.findings == []

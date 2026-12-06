"""T6 acceptance tests: Harness ID isolation, 120K byte budget trimming, tool whitelist."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from fdim.core.config import PROJECT_ROOT
from fdim.core.errors import FDIMError, InternalErrorCode
from fdim.core.schemas.facts import ClinicalFact
from fdim.domain.harness import ContextHarness, validate_tool_allowed
from fdim.domain.skills import SkillsRegistry


def _sample_facts() -> list[ClinicalFact]:
    now = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)
    return [
        ClinicalFact(
            fact_id="FACT-0001",
            patient_id="PAT-1",
            encounter_id="ENC-1",
            fact_type="symptom",
            name="胸痛",
            assertion="negative",
            temporality="current",
            event_time=now,
            recorded_at=now,
            source_id="SRC:clinical_documents:DOC-1",
            quote="无胸闷、胸痛、呼吸困难",
            extraction_path="llm_extracted",
        ),
        ClinicalFact(
            fact_id="FACT-0002",
            patient_id="PAT-1",
            encounter_id="ENC-1",
            fact_type="lab_result",
            name="CEA",
            value="8.6",
            unit="ng/mL",
            assertion="positive",
            temporality="current",
            event_time=now,
            recorded_at=now,
            source_id="SRC:structured_clinical_data:LAB-1",
            quote="CEA: 8.6 ng/mL",
            extraction_path="code_mapped",
        ),
        ClinicalFact(
            fact_id="FACT-0003",
            patient_id="PAT-1",
            encounter_id="ENC-1",
            fact_type="medical_history",
            name="无关既往史",
            assertion="positive",
            temporality="historical",
            source_id="SRC:clinical_documents:DOC-2",
            quote="2010年阑尾炎手术",
            extraction_path="llm_extracted",
        ),
    ]


def test_harness_isolates_facts_and_upstream_outputs_by_id() -> None:
    """Context assembly must include only declared fact_ids and upstream_task_ids."""
    harness = ContextHarness(skills=SkillsRegistry(PROJECT_ROOT / "skills"))
    packet, messages = harness.assemble(
        node_name="m3_analyze",
        department="thoracic_surgery",
        problem_payload="评估右肺结节",
        output_schema_text="M3Output JSON Schema",
        facts=_sample_facts(),
        fact_ids=["FACT-0001", "FACT-0002"],
        upstream_outputs={
            "TASK-01": {"conclusion": "病灶A腺癌"},
            "TASK-99": {"conclusion": "无关任务产物"},
        },
        upstream_task_ids=["TASK-01"],
        problem_card_ids=["THX-PC-001"],
    )

    body = messages[1]["content"]
    assert "FACT-0001" in body
    assert "FACT-0002" in body
    assert "FACT-0003" not in body
    assert "病灶A腺癌" in body
    assert "无关任务产物" not in body
    assert "THX-PC-001" in packet.sections["procedures"]
    assert packet.trimmed_steps == []


def test_harness_trims_examples_then_redundancy_preserving_clinical_invariants() -> None:
    """Over-budget context drops examples and redundant duplicates without losing protected core."""
    harness = ContextHarness(
        skills=SkillsRegistry(PROJECT_ROOT / "skills"),
        max_context_bytes=3200,
    )
    redundant_lines = ["[REDUNDANT] 医院模板声明页眉重复内容" * 6 for _ in range(30)]
    big_examples = "示例样例输出 " * 200

    packet, messages = harness.assemble(
        node_name="m3_analyze",
        department="thoracic_surgery",
        problem_payload="矛盾证据核查：右肺结节与纵隔占位",
        output_schema_text="REQUIRED_OUTPUT_SCHEMA_M3",
        facts=_sample_facts()[:2],
        fact_ids=["FACT-0001", "FACT-0002"],
        problem_card_ids=["THX-PC-001"],
        examples_text=big_examples,
        extra_background_lines=redundant_lines,
    )

    assert packet.trimmed_steps == ["drop_examples", "deduplicate_redundancy"]
    assert packet.final_bytes <= 3200
    assert packet.sections["examples"] == ""
    # Protected clinical invariants must remain 100% intact
    combined = messages[1]["content"]
    assert "negative" in combined
    assert "无胸闷、胸痛、呼吸困难" in combined
    assert "8.6" in combined and "ng/mL" in combined
    assert "event_time=" in combined and "recorded_at=" in combined
    assert "SRC:clinical_documents:DOC-1" in combined
    assert "REQUIRED_OUTPUT_SCHEMA_M3" in combined


def test_harness_raises_context_budget_exceeded_never_silently_truncates() -> None:
    """When protected content itself exceeds budget, raise CONTEXT_BUDGET_EXCEEDED explicitly."""
    harness = ContextHarness(
        skills=SkillsRegistry(PROJECT_ROOT / "skills"),
        max_context_bytes=500,
    )
    with pytest.raises(FDIMError) as exc_info:
        harness.assemble(
            node_name="m3_analyze",
            department="thoracic_surgery",
            problem_payload="评估",
            output_schema_text="M3Output",
            facts=_sample_facts(),
            problem_card_ids=["THX-PC-001"],
        )

    assert exc_info.value.code == InternalErrorCode.CONTEXT_BUDGET_EXCEEDED


def test_tool_whitelist_allows_m3_m6_m7_and_blocks_shell_or_writeback() -> None:
    """Only M3, M6, M7 are permitted; Shell or HIS writeback tools must be rejected."""
    for ok in ("M3", "M6", "M7"):
        validate_tool_allowed(ok)

    for bad in ("SHELL", "HIS_WRITEBACK", "BASH", "M1"):
        with pytest.raises(FDIMError) as exc_info:
            validate_tool_allowed(bad)
        assert exc_info.value.code == InternalErrorCode.TOOL_NOT_ALLOWED

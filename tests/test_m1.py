"""T4 acceptance tests: M1 dual-path extraction, dual-time separation, contiguous quote check."""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from fdim.core.config import PROJECT_ROOT
from fdim.core.protocols import LLMCallResult
from fdim.core.schemas.api import AuthContext
from fdim.core.schemas.facts import CompactFactCandidate, CompactFactExtractionResponse
from fdim.core.schemas.his import HISCategoryResult, PatientDataBundle, SourceRecord
from fdim.domain.his import HISDataFetcher
from fdim.domain.m1 import M1FactExtractor, is_contiguous_quote
from fdim.infra.his_client import SeedMockHISClient


class _ScriptedM1LLM:
    """Deterministic stub LLM returning scripted CompactFactExtractionResponse batches."""

    def __init__(self, responses: list[CompactFactExtractionResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def complete_structured[T: BaseModel](
        self,
        *,
        node_name: str,
        messages: list[dict[str, str]],
        response_schema: type[T],
        timeout_seconds: float,
    ) -> LLMCallResult[T]:
        self.calls.append({"node_name": node_name, "messages": messages})
        parsed = self._responses.pop(0) if self._responses else CompactFactExtractionResponse()
        assert isinstance(parsed, response_schema)
        return LLMCallResult(
            parsed=parsed,
            provider="stub",
            model_name="stub-m1-lora",
            prompt_tokens=100,
            completion_tokens=40,
            total_tokens=140,
            latency_ms=5,
        )


def _auth() -> AuthContext:
    return AuthContext(
        actor_id="DOC-THX-01",
        department_code="THORACIC_SURGERY",
        request_id="req-m1-001",
    )


async def test_m1_code_mapped_structured_fields_never_call_llm() -> None:
    """Structured lab/vital/diagnosis/order fields map deterministically with zero LLM calls."""
    now = datetime(2026, 12, 4, 11, 20, tzinfo=UTC)
    event_t = datetime(2026, 12, 4, 7, 30, tzinfo=UTC)
    bundle = PatientDataBundle(
        patient_id="PAT-S1",
        encounter_id="ENC-S1",
        fetched_at=now,
        categories={
            "patient_demographics": HISCategoryResult(
                category="patient_demographics",
                data_status="present",
                records=[
                    {
                        "record_id": "D1",
                        "patient_id": "PAT-S1",
                        "sex": "M",
                        "age_years": 60,
                        "smoking_history": "吸烟20年",
                        "allergies": ["青霉素"],
                    }
                ],
            ),
            "encounter_info": HISCategoryResult(
                category="encounter_info",
                data_status="present",
                records=[
                    {
                        "record_id": "E1",
                        "patient_id": "PAT-S1",
                        "encounter_id": "ENC-S1",
                        "admission_time": now.isoformat(),
                        "department": "thoracic_surgery",
                        "admission_diagnosis": "右肺结节待查",
                    }
                ],
            ),
            "structured_clinical_data": HISCategoryResult(
                category="structured_clinical_data",
                data_status="present",
                records=[
                    {
                        "record_id": "L1",
                        "patient_id": "PAT-S1",
                        "encounter_id": "ENC-S1",
                        "subtype": "lab",
                        "item_name": "癌胚抗原(CEA)",
                        "event_time": event_t.isoformat(),
                        "recorded_at": now.isoformat(),
                        "value": "8.6",
                        "unit": "ng/mL",
                        "reference_range": "0-5.0",
                        "abnormal_flag": "H",
                    },
                    {
                        "record_id": "O1",
                        "patient_id": "PAT-S1",
                        "encounter_id": "ENC-S1",
                        "subtype": "order",
                        "item_name": "利伐沙班片",
                        "event_time": event_t.isoformat(),
                        "recorded_at": now.isoformat(),
                        "drug_or_item": "利伐沙班片",
                        "dosage": "15mg",
                        "frequency": "qd",
                    },
                ],
            ),
            "clinical_documents": HISCategoryResult(
                category="clinical_documents", data_status="absent", records=[]
            ),
            "latest_outpatient_record": HISCategoryResult(
                category="latest_outpatient_record", data_status="absent", records=[]
            ),
        },
        sources=[
            SourceRecord(
                source_id="SRC:patient_demographics:D1",
                category="patient_demographics",
                record_id="D1",
                patient_id="PAT-S1",
                encounter_id="ENC-S1",
                title="基本资料",
                raw_text="性别:M；年龄:60岁；吸烟史:吸烟20年；过敏史:青霉素",
            ),
            SourceRecord(
                source_id="SRC:encounter_info:E1",
                category="encounter_info",
                record_id="E1",
                patient_id="PAT-S1",
                encounter_id="ENC-S1",
                title="住院信息",
                raw_text="入院诊断:右肺结节待查",
                event_time=now,
                recorded_at=now,
            ),
            SourceRecord(
                source_id="SRC:structured_clinical_data:L1",
                category="structured_clinical_data",
                record_id="L1",
                patient_id="PAT-S1",
                encounter_id="ENC-S1",
                title="癌胚抗原(CEA)",
                raw_text="癌胚抗原(CEA): 8.6 ng/mL[H]（参考范围:0-5.0）",
                event_time=event_t,
                recorded_at=now,
            ),
            SourceRecord(
                source_id="SRC:structured_clinical_data:O1",
                category="structured_clinical_data",
                record_id="O1",
                patient_id="PAT-S1",
                encounter_id="ENC-S1",
                title="利伐沙班片",
                raw_text="医嘱:利伐沙班片 15mg qd",
                event_time=event_t,
                recorded_at=now,
            ),
        ],
    )

    llm = _ScriptedM1LLM([])
    extractor = M1FactExtractor(llm=llm)
    result = await extractor.extract(bundle)

    assert len(llm.calls) == 0
    assert result.bundle.processing.code_mapped_count == len(result.bundle.facts)
    assert result.bundle.processing.llm_extracted_count == 0

    lab_facts = [f for f in result.bundle.facts if f.fact_type == "lab_result"]
    assert len(lab_facts) == 1
    assert lab_facts[0].value == "8.6"
    assert lab_facts[0].unit == "ng/mL"
    assert lab_facts[0].reference_range == "0-5.0"
    assert lab_facts[0].event_time == event_t
    assert lab_facts[0].recorded_at == now
    assert lab_facts[0].extraction_path == "code_mapped"


async def test_m1_non_contiguous_quote_triggers_repair_once_and_succeeds() -> None:
    """Rewritten non-contiguous quote '无胸痛' vs '无胸闷、胸痛、呼吸困难' triggers repair once."""
    client = SeedMockHISClient(PROJECT_ROOT / "data" / "seed" / "cases")
    bundle = await HISDataFetcher(client=client, retry_backoff_seconds=0.0).fetch_patient_bundle(
        patient_id="PAT-THX-001",
        encounter_id="ENC-THX-2026-001",
        auth=_auth(),
    )

    # Free-text sources in CASE-THX-001: EXAM-001-CT, DOC-001-ADM, OP-001-LAST
    llm = _ScriptedM1LLM(
        [
            # 1. EXAM-001-CT valid
            CompactFactExtractionResponse(
                candidates=[
                    CompactFactCandidate(
                        fact_type="imaging_finding",
                        name="右肺上叶实性结节",
                        value="18mm×15mm",
                        assertion="positive",
                        temporality="current",
                        quote="右肺上叶尖后段见一约18mm×15mm实性结节",
                    )
                ]
            ),
            # 2. DOC-001-ADM first attempt: rewritten non-contiguous quote "无胸痛" -> must fail!
            CompactFactExtractionResponse(
                candidates=[
                    CompactFactCandidate(
                        fact_type="symptom",
                        name="胸痛",
                        assertion="negative",
                        temporality="current",
                        quote="无胸痛",
                    )
                ]
            ),
            # 2b. DOC-001-ADM repair attempt: exact contiguous quote -> must pass!
            CompactFactExtractionResponse(
                candidates=[
                    CompactFactCandidate(
                        fact_type="symptom",
                        name="胸痛",
                        assertion="negative",
                        temporality="current",
                        quote="无胸闷、胸痛、呼吸困难",
                    )
                ]
            ),
            # 3. OP-001-LAST valid historical outpatient finding
            CompactFactExtractionResponse(
                candidates=[
                    CompactFactCandidate(
                        fact_type="imaging_finding",
                        name="外院右肺上叶结节",
                        value="14mm",
                        assertion="positive",
                        temporality="historical",
                        quote="外院胸部CT示右肺上叶结节14mm",
                    )
                ]
            ),
        ]
    )

    extractor = M1FactExtractor(llm=llm)
    result = await extractor.extract(bundle)

    assert len(llm.calls) == 4  # 3 sources + 1 repair call
    assert result.bundle.processing.repaired_count == 1
    assert result.bundle.processing.rejected_quote_count == 0
    neg_symptoms = [
        f for f in result.bundle.facts if f.fact_type == "symptom" and f.assertion == "negative"
    ]
    assert len(neg_symptoms) == 1
    assert neg_symptoms[0].quote == "无胸闷、胸痛、呼吸困难"
    assert neg_symptoms[0].patient_id == "PAT-THX-001"
    assert neg_symptoms[0].encounter_id == "ENC-THX-2026-001"


async def test_m1_persistent_non_contiguous_quote_rejected_with_warning() -> None:
    """If repair attempt still produces non-contiguous quote, reject candidate and log warning."""
    now = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    src = SourceRecord(
        source_id="SRC:clinical_documents:DOC-X",
        category="clinical_documents",
        record_id="DOC-X",
        patient_id="PAT-X",
        encounter_id="ENC-X",
        title="入院记录",
        raw_text="患者无胸闷、胸痛、呼吸困难。",
        event_time=now,
        recorded_at=now,
    )
    bundle = PatientDataBundle(
        patient_id="PAT-X",
        encounter_id="ENC-X",
        fetched_at=now,
        categories={
            "patient_demographics": HISCategoryResult(
                category="patient_demographics", data_status="absent", records=[]
            ),
            "encounter_info": HISCategoryResult(
                category="encounter_info", data_status="absent", records=[]
            ),
            "structured_clinical_data": HISCategoryResult(
                category="structured_clinical_data", data_status="absent", records=[]
            ),
            "clinical_documents": HISCategoryResult(
                category="clinical_documents",
                data_status="present",
                records=[
                    {
                        "record_id": "DOC-X",
                        "patient_id": "PAT-X",
                        "encounter_id": "ENC-X",
                        "doc_type": "admission_note",
                        "title": "入院记录",
                        "content": src.raw_text,
                        "event_time": now.isoformat(),
                        "recorded_at": now.isoformat(),
                    }
                ],
            ),
            "latest_outpatient_record": HISCategoryResult(
                category="latest_outpatient_record", data_status="absent", records=[]
            ),
        },
        sources=[src],
    )

    bad = CompactFactExtractionResponse(
        candidates=[
            CompactFactCandidate(
                fact_type="symptom",
                name="胸痛",
                assertion="negative",
                temporality="current",
                quote="无胸痛",
            )
        ]
    )
    llm = _ScriptedM1LLM([bad, bad])
    result = await M1FactExtractor(llm=llm).extract(bundle)

    assert len(llm.calls) == 2
    assert result.bundle.processing.rejected_quote_count == 1
    assert len(result.bundle.facts) == 0
    assert any("M1_NON_CONTIGUOUS_QUOTE" in w for w in result.bundle.processing.warnings)


def test_is_contiguous_quote_helper_and_clean_imports() -> None:
    """Verify contiguous quote matcher and zero infra/framework imports in domain/m1.py."""
    assert is_contiguous_quote("无胸闷、胸痛、呼吸困难", "患者无胸闷、胸痛、呼吸困难。") is True
    assert is_contiguous_quote("无胸痛", "患者无胸闷、胸痛、呼吸困难。") is False
    assert is_contiguous_quote("   ", "任意文本") is False

    m1_file = Path(__file__).resolve().parents[1] / "src" / "fdim" / "domain" / "m1.py"
    tree = ast.parse(m1_file.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(("fdim.infra", "fdim.api", "fastapi", "sqlalchemy"))

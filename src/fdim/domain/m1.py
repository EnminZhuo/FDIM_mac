"""M1 clinical fact extraction: field-level dual path & contiguous quote verification."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from fdim.core.errors import InternalErrorCode
from fdim.core.protocols import LLMCallResult, LLMClient
from fdim.core.schemas.facts import (
    Assertion,
    ClinicalFact,
    ClinicalFactBundle,
    CompactFactCandidate,
    CompactFactExtractionResponse,
    EncounterSummary,
    M1ProcessingSummary,
    PatientProfile,
)
from fdim.core.schemas.his import PatientDataBundle, SourceRecord
from fdim.domain.his import make_source_id


def is_contiguous_quote(quote: str, raw_text: str) -> bool:
    """Check whether quote.strip() appears verbatim as a contiguous substring of raw_text."""
    normalized = quote.strip()
    if not normalized:
        return False
    return normalized in raw_text


@dataclass(slots=True)
class M1ExecutionResult:
    """Output of M1 extraction along with per-attempt LLM usage telemetry."""

    bundle: ClinicalFactBundle
    llm_calls: list[LLMCallResult[Any]] = field(default_factory=list)


def _parse_iso_dt(value: str | datetime | None) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value)


class M1FactExtractor:
    """Field-level dual-path extractor: deterministic code mapping + LLM free-text extraction."""

    def __init__(
        self,
        *,
        llm: LLMClient,
        timeout_seconds: float = 60.0,
        max_repair_attempts: int = 1,
    ) -> None:
        self._llm = llm
        self._timeout_seconds = timeout_seconds
        self._max_repair_attempts = max_repair_attempts

    async def extract(self, data_bundle: PatientDataBundle) -> M1ExecutionResult:
        """Transform authorized PatientDataBundle into frozen 5-field ClinicalFactBundle."""
        source_by_id: dict[str, SourceRecord] = {s.source_id: s for s in data_bundle.sources}
        facts: list[ClinicalFact] = []
        encounters: list[EncounterSummary] = []
        llm_calls: list[LLMCallResult[Any]] = []
        processing = M1ProcessingSummary()

        next_fact_seq = 1

        def _next_fact_id() -> str:
            nonlocal next_fact_seq
            fid = f"FACT-{next_fact_seq:04d}"
            next_fact_seq += 1
            return fid

        # 1. Code-mapped path: Patient Demographics
        profile = PatientProfile(patient_id=data_bundle.patient_id)
        demo_cat = data_bundle.categories.get("patient_demographics")
        if demo_cat and demo_cat.data_status == "present" and demo_cat.records:
            rec = demo_cat.records[0]
            sid = make_source_id("patient_demographics", rec["record_id"])
            profile = PatientProfile(
                patient_id=data_bundle.patient_id,
                sex=rec.get("sex", "U"),
                age_years=rec.get("age_years"),
                ethnicity=rec.get("ethnicity"),
                blood_type=rec.get("blood_type"),
                smoking_history=rec.get("smoking_history"),
                allergies=list(rec.get("allergies", [])),
            )
            if rec.get("smoking_history"):
                facts.append(
                    ClinicalFact(
                        fact_id=_next_fact_id(),
                        patient_id=data_bundle.patient_id,
                        encounter_id=data_bundle.encounter_id,
                        fact_type="risk_factor",
                        name="吸烟史",
                        value=rec["smoking_history"],
                        assertion="negative" if "无吸烟" in rec["smoking_history"] else "positive",
                        temporality="historical",
                        source_id=sid,
                        quote=f"吸烟史:{rec['smoking_history']}",
                        extraction_path="code_mapped",
                    )
                )
                processing.code_mapped_count += 1
            for allergy in rec.get("allergies", []):
                facts.append(
                    ClinicalFact(
                        fact_id=_next_fact_id(),
                        patient_id=data_bundle.patient_id,
                        encounter_id=data_bundle.encounter_id,
                        fact_type="risk_factor",
                        name="药物过敏史",
                        value=allergy,
                        assertion="positive",
                        temporality="historical",
                        source_id=sid,
                        quote=allergy,
                        extraction_path="code_mapped",
                    )
                )
                processing.code_mapped_count += 1

        # 2. Code-mapped path: Current Inpatient Encounter Info
        enc_cat = data_bundle.categories.get("encounter_info")
        if enc_cat and enc_cat.data_status == "present" and enc_cat.records:
            rec = enc_cat.records[0]
            sid = make_source_id("encounter_info", rec["record_id"])
            adm_time = _parse_iso_dt(rec["admission_time"])
            assert adm_time is not None
            encounters.append(
                EncounterSummary(
                    encounter_id=data_bundle.encounter_id,
                    encounter_kind="inpatient_current",
                    department=rec["department"],
                    timestamp=adm_time,
                    chief_complaint=rec.get("chief_complaint"),
                    summary=rec.get("admission_diagnosis"),
                )
            )
            if rec.get("admission_diagnosis"):
                facts.append(
                    ClinicalFact(
                        fact_id=_next_fact_id(),
                        patient_id=data_bundle.patient_id,
                        encounter_id=data_bundle.encounter_id,
                        fact_type="diagnosis",
                        name=rec["admission_diagnosis"],
                        assertion=(
                            "suspected" if "待查" in rec["admission_diagnosis"] else "positive"
                        ),
                        temporality="current",
                        event_time=adm_time,
                        recorded_at=adm_time,
                        source_id=sid,
                        quote=f"入院诊断:{rec['admission_diagnosis']}",
                        extraction_path="code_mapped",
                    )
                )
                processing.code_mapped_count += 1

        # 3. Field-level split for structured_clinical_data
        free_text_sources: list[SourceRecord] = []
        struct_cat = data_bundle.categories.get("structured_clinical_data")
        if struct_cat and struct_cat.data_status == "present":
            for rec in struct_cat.records:
                sid = make_source_id("structured_clinical_data", rec["record_id"])
                subtype = rec["subtype"]
                if subtype == "exam_report":
                    if sid in source_by_id:
                        free_text_sources.append(source_by_id[sid])
                    continue

                event_dt = _parse_iso_dt(rec.get("event_time"))
                recorded_dt = _parse_iso_dt(rec.get("recorded_at"))
                raw_quote = source_by_id[sid].raw_text if sid in source_by_id else rec["item_name"]

                if subtype == "lab":
                    facts.append(
                        ClinicalFact(
                            fact_id=_next_fact_id(),
                            patient_id=data_bundle.patient_id,
                            encounter_id=data_bundle.encounter_id,
                            fact_type="lab_result",
                            name=rec["item_name"],
                            value=rec.get("value"),
                            unit=rec.get("unit"),
                            reference_range=rec.get("reference_range"),
                            assertion="positive",
                            temporality="current",
                            event_time=event_dt,
                            recorded_at=recorded_dt,
                            source_id=sid,
                            quote=raw_quote,
                            extraction_path="code_mapped",
                        )
                    )
                    processing.code_mapped_count += 1
                elif subtype == "vital":
                    facts.append(
                        ClinicalFact(
                            fact_id=_next_fact_id(),
                            patient_id=data_bundle.patient_id,
                            encounter_id=data_bundle.encounter_id,
                            fact_type="sign",
                            name=rec["item_name"],
                            value=rec.get("value"),
                            unit=rec.get("unit"),
                            reference_range=rec.get("reference_range"),
                            assertion="positive",
                            temporality="current",
                            event_time=event_dt,
                            recorded_at=recorded_dt,
                            source_id=sid,
                            quote=raw_quote,
                            extraction_path="code_mapped",
                        )
                    )
                    processing.code_mapped_count += 1
                elif subtype == "diagnosis":
                    status_map: dict[str | None, Assertion] = {
                        "confirmed": "positive",
                        "suspected": "suspected",
                        "ruled_out": "negative",
                    }
                    facts.append(
                        ClinicalFact(
                            fact_id=_next_fact_id(),
                            patient_id=data_bundle.patient_id,
                            encounter_id=data_bundle.encounter_id,
                            fact_type="diagnosis",
                            name=rec.get("diagnosis_text") or rec["item_name"],
                            assertion=status_map.get(rec.get("diagnosis_status"), "unknown"),
                            temporality="current",
                            event_time=event_dt,
                            recorded_at=recorded_dt,
                            source_id=sid,
                            quote=raw_quote,
                            extraction_path="code_mapped",
                        )
                    )
                    processing.code_mapped_count += 1
                elif subtype == "order":
                    dosage_str = " ".join(
                        part for part in (rec.get("dosage"), rec.get("frequency")) if part
                    )
                    facts.append(
                        ClinicalFact(
                            fact_id=_next_fact_id(),
                            patient_id=data_bundle.patient_id,
                            encounter_id=data_bundle.encounter_id,
                            fact_type="medication",
                            name=rec.get("drug_or_item") or rec["item_name"],
                            value=dosage_str or rec.get("status"),
                            assertion="positive",
                            temporality="current",
                            event_time=event_dt,
                            recorded_at=recorded_dt,
                            source_id=sid,
                            quote=raw_quote,
                            extraction_path="code_mapped",
                        )
                    )
                    processing.code_mapped_count += 1

        # 4. Clinical documents -> free-text LLM path
        docs_cat = data_bundle.categories.get("clinical_documents")
        if docs_cat and docs_cat.data_status == "present":
            for rec in docs_cat.records:
                sid = make_source_id("clinical_documents", rec["record_id"])
                if sid in source_by_id:
                    free_text_sources.append(source_by_id[sid])

        # 5. Latest pre-admission outpatient record (structured + free-text split)
        op_cat = data_bundle.categories.get("latest_outpatient_record")
        if op_cat and op_cat.data_status == "present":
            for rec in op_cat.records:
                sid = make_source_id("latest_outpatient_record", rec["record_id"])
                visit_dt = _parse_iso_dt(rec["visit_time"])
                assert visit_dt is not None
                encounters.append(
                    EncounterSummary(
                        encounter_id=rec["outpatient_visit_id"],
                        encounter_kind="outpatient_latest",
                        department=rec["department"],
                        timestamp=visit_dt,
                        chief_complaint=rec.get("chief_complaint"),
                        summary=rec.get("note_text"),
                    )
                )
                for dx in rec.get("outpatient_diagnoses", []):
                    facts.append(
                        ClinicalFact(
                            fact_id=_next_fact_id(),
                            patient_id=data_bundle.patient_id,
                            encounter_id=data_bundle.encounter_id,
                            fact_type="diagnosis",
                            name=dx,
                            assertion="suspected" if "待查" in dx else "positive",
                            temporality="historical",
                            event_time=visit_dt,
                            recorded_at=visit_dt,
                            source_id=sid,
                            quote=dx,
                            extraction_path="code_mapped",
                        )
                    )
                    processing.code_mapped_count += 1
                for rx in rec.get("prescriptions", []):
                    facts.append(
                        ClinicalFact(
                            fact_id=_next_fact_id(),
                            patient_id=data_bundle.patient_id,
                            encounter_id=data_bundle.encounter_id,
                            fact_type="medication",
                            name=rx,
                            assertion="positive",
                            temporality="historical",
                            event_time=visit_dt,
                            recorded_at=visit_dt,
                            source_id=sid,
                            quote=rx,
                            extraction_path="code_mapped",
                        )
                    )
                    processing.code_mapped_count += 1
                if (rec.get("exam_summaries") or rec.get("note_text")) and sid in source_by_id:
                    free_text_sources.append(source_by_id[sid])

        # 6. LLM free-text extraction path with contiguous quote verification & 1x repair
        for src in free_text_sources:
            valid_candidates, calls, repaired, rejected, warns = await self._extract_source_text(
                src
            )
            llm_calls.extend(calls)
            processing.repaired_count += repaired
            processing.rejected_quote_count += rejected
            processing.warnings.extend(warns)

            for cand in valid_candidates:
                facts.append(
                    ClinicalFact(
                        fact_id=_next_fact_id(),
                        patient_id=data_bundle.patient_id,
                        encounter_id=data_bundle.encounter_id,
                        fact_type=cand.fact_type,
                        name=cand.name,
                        value=cand.value,
                        unit=cand.unit,
                        assertion=cand.assertion,
                        temporality=cand.temporality,
                        event_time=cand.event_time or src.event_time,
                        recorded_at=src.recorded_at,
                        source_id=src.source_id,
                        quote=cand.quote.strip(),
                        extraction_path="llm_extracted",
                    )
                )
                processing.llm_extracted_count += 1

        fact_bundle = ClinicalFactBundle(
            patient_profile=profile,
            encounters=encounters,
            facts=facts,
            sources=list(data_bundle.sources),
            processing=processing,
        )
        return M1ExecutionResult(bundle=fact_bundle, llm_calls=llm_calls)

    async def _extract_source_text(
        self,
        source: SourceRecord,
    ) -> tuple[list[CompactFactCandidate], list[LLMCallResult[Any]], int, int, list[str]]:
        calls: list[LLMCallResult[Any]] = []
        messages = [
            {
                "role": "system",
                "content": (
                    "你是M1临床事实抽取器。仅输出紧凑候选事实，每条quote必须为原文精确连续子串，"
                    "严禁改写或跨句拼接，并严格区分assertion与temporality。"
                ),
            },
            {
                "role": "user",
                "content": (
                    f"source_id={source.source_id}\n"
                    f"title={source.title}\n"
                    f"raw_text={source.raw_text}"
                ),
            },
        ]
        res = await self._llm.complete_structured(
            node_name="m1_extract",
            messages=messages,
            response_schema=CompactFactExtractionResponse,
            timeout_seconds=self._timeout_seconds,
        )
        calls.append(res)

        valid, invalid = self._partition_candidates(res.parsed.candidates, source.raw_text)
        if not invalid:
            return valid, calls, 0, 0, []

        repaired_count = 0
        warnings: list[str] = []

        if self._max_repair_attempts > 0:
            bad_quotes = [c.quote for c in invalid]
            repair_messages = [
                *messages,
                {
                    "role": "user",
                    "content": (
                        f"错误码 {InternalErrorCode.M1_NON_CONTIGUOUS_QUOTE.value}："
                        f"以下 quote 不是原文连续子串：{bad_quotes}。"
                        f"请仅从 raw_text 中原样截取连续子串修复后重新输出。"
                    ),
                },
            ]
            repair_res = await self._llm.complete_structured(
                node_name="m1_extract_repair",
                messages=repair_messages,
                response_schema=CompactFactExtractionResponse,
                timeout_seconds=self._timeout_seconds,
            )
            calls.append(repair_res)
            repaired_valid, still_invalid = self._partition_candidates(
                repair_res.parsed.candidates, source.raw_text
            )
            if repaired_valid:
                repaired_count += len(repaired_valid)
                valid = repaired_valid
            invalid = still_invalid

        rejected_count = len(invalid)
        if rejected_count > 0:
            warnings.append(
                f"{InternalErrorCode.M1_NON_CONTIGUOUS_QUOTE.value}: rejected {rejected_count} "
                f"candidate(s) in {source.source_id} after repair"
            )
        return valid, calls, repaired_count, rejected_count, warnings

    @staticmethod
    def _partition_candidates(
        candidates: list[CompactFactCandidate],
        raw_text: str,
    ) -> tuple[list[CompactFactCandidate], list[CompactFactCandidate]]:
        valid: list[CompactFactCandidate] = []
        invalid: list[CompactFactCandidate] = []
        for cand in candidates:
            if is_contiguous_quote(cand.quote, raw_text):
                valid.append(cand)
            else:
                invalid.append(cand)
        return valid, invalid

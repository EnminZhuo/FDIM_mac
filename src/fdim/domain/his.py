"""Domain HIS ingestion with 3-layer checkpoints and strict patient/encounter binding."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from fdim.core.errors import (
    ExternalErrorCode,
    FDIMError,
    InternalErrorCode,
    redact_text,
    sanitize_sensitive_data,
)
from fdim.core.protocols import HISUpstreamClient
from fdim.core.schemas.api import AuthContext
from fdim.core.schemas.his import (
    ClinicalDocumentRecord,
    EncounterInfoRecord,
    HISCategory,
    HISCategoryResult,
    LatestOutpatientRecord,
    PatientDataBundle,
    PatientDemographicsRecord,
    SourceRecord,
    StructuredClinicalRecord,
    UpstreamHISEnvelope,
)

ALL_HIS_CATEGORIES: tuple[HISCategory, ...] = (
    "patient_demographics",
    "encounter_info",
    "structured_clinical_data",
    "clinical_documents",
    "latest_outpatient_record",
)

_RECORD_SCHEMA_BY_CATEGORY: dict[HISCategory, type[Any]] = {
    "patient_demographics": PatientDemographicsRecord,
    "encounter_info": EncounterInfoRecord,
    "structured_clinical_data": StructuredClinicalRecord,
    "clinical_documents": ClinicalDocumentRecord,
    "latest_outpatient_record": LatestOutpatientRecord,
}


class HISAuthError(Exception):
    """Raised immediately on upstream HTTP 401 with guaranteed credential redaction."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.http_status = 401
        self.external_code = ExternalErrorCode.UNAUTHORIZED
        self.safe_message = redact_text(message)
        self.details: dict[str, Any] = (
            sanitize_sensitive_data(details) if details is not None else {}
        )
        super().__init__(self.safe_message)

    def to_safe_dict(self, *, request_id: str | None = None) -> dict[str, Any]:
        """Serialize authentication failure safely without exposing credentials."""
        return {
            "code": self.external_code.value,
            "message": self.safe_message,
            "request_id": request_id,
            "details": sanitize_sensitive_data(self.details),
        }


def make_source_id(category: HISCategory, record_id: str) -> str:
    """Build deterministic backend-bound source_id (contracts.md §1.4)."""
    return f"SRC:{category}:{record_id}"


def _build_source_record(
    *,
    category: HISCategory,
    record: Any,
    patient_id: str,
    encounter_id: str,
) -> SourceRecord:
    """Convert a validated typed HIS record into a backend-bound SourceRecord."""
    source_id = make_source_id(category, record.record_id)

    if isinstance(record, PatientDemographicsRecord):
        parts = [f"性别:{record.sex}", f"年龄:{record.age_years}岁"]
        if record.ethnicity:
            parts.append(f"民族:{record.ethnicity}")
        if record.blood_type:
            parts.append(f"血型:{record.blood_type}")
        if record.smoking_history:
            parts.append(f"吸烟史:{record.smoking_history}")
        if record.allergies:
            parts.append(f"过敏史:{'、'.join(record.allergies)}")
        return SourceRecord(
            source_id=source_id,
            category=category,
            record_id=record.record_id,
            patient_id=patient_id,
            encounter_id=encounter_id,
            title="患者基本资料",
            raw_text="；".join(parts),
        )

    if isinstance(record, EncounterInfoRecord):
        parts = [
            f"住院科室:{record.department}",
            f"入院时间:{record.admission_time.isoformat()}",
        ]
        if record.chief_complaint:
            parts.append(f"主诉:{record.chief_complaint}")
        if record.admission_diagnosis:
            parts.append(f"入院诊断:{record.admission_diagnosis}")
        return SourceRecord(
            source_id=source_id,
            category=category,
            record_id=record.record_id,
            patient_id=patient_id,
            encounter_id=encounter_id,
            title="当前住院信息",
            raw_text="；".join(parts),
            event_time=record.admission_time,
            recorded_at=record.admission_time,
        )

    if isinstance(record, StructuredClinicalRecord):
        if record.subtype == "exam_report":
            raw_text = (
                f"{record.item_name}（{record.modality or '检查'}）："
                f"所见：{record.findings or ''}；印象：{record.impression or ''}"
            )
        elif record.subtype in {"lab", "vital"}:
            unit = f" {record.unit}" if record.unit else ""
            ref = f"（参考范围:{record.reference_range}）" if record.reference_range else ""
            flag = f"[{record.abnormal_flag}]" if record.abnormal_flag else ""
            raw_text = f"{record.item_name}: {record.value or ''}{unit}{flag}{ref}"
        elif record.subtype == "diagnosis":
            raw_text = f"既有诊断:{record.diagnosis_text or record.item_name}"
        else:
            order_bits = [
                record.drug_or_item or record.item_name,
                record.dosage or "",
                record.frequency or "",
                record.status or "",
            ]
            raw_text = "医嘱:" + " ".join(bit for bit in order_bits if bit)

        return SourceRecord(
            source_id=source_id,
            category=category,
            record_id=record.record_id,
            patient_id=patient_id,
            encounter_id=encounter_id,
            title=record.item_name,
            raw_text=raw_text,
            event_time=record.event_time,
            recorded_at=record.recorded_at,
        )

    if isinstance(record, ClinicalDocumentRecord):
        return SourceRecord(
            source_id=source_id,
            category=category,
            record_id=record.record_id,
            patient_id=patient_id,
            encounter_id=encounter_id,
            title=record.title,
            raw_text=record.content,
            event_time=record.event_time,
            recorded_at=record.recorded_at,
        )

    if isinstance(record, LatestOutpatientRecord):
        parts = [f"入院前最近一次门诊({record.visit_time.isoformat()}, {record.department})"]
        if record.chief_complaint:
            parts.append(f"主诉:{record.chief_complaint}")
        if record.outpatient_diagnoses:
            parts.append(f"门诊诊断:{'、'.join(record.outpatient_diagnoses)}")
        if record.exam_summaries:
            parts.append(f"门诊检查:{'；'.join(record.exam_summaries)}")
        if record.prescriptions:
            parts.append(f"门诊处方:{'；'.join(record.prescriptions)}")
        if record.note_text:
            parts.append(f"门诊记录:{record.note_text}")
        return SourceRecord(
            source_id=source_id,
            category=category,
            record_id=record.record_id,
            patient_id=patient_id,
            encounter_id=encounter_id,
            title="入院前最近一次门诊资料",
            raw_text="；".join(parts),
            event_time=record.visit_time,
            recorded_at=record.visit_time,
        )

    raise TypeError(f"Unsupported HIS record type: {type(record)!r}")


class HISDataFetcher:
    """Fetches all 5 HIS categories and enforces the 3-layer checkpoint matrix."""

    def __init__(
        self,
        *,
        client: HISUpstreamClient,
        max_transport_retries: int = 2,
        retry_backoff_seconds: float = 0.05,
    ) -> None:
        self._client = client
        self._max_transport_retries = max_transport_retries
        self._retry_backoff_seconds = retry_backoff_seconds

    async def fetch_patient_bundle(
        self,
        *,
        patient_id: str,
        encounter_id: str,
        auth: AuthContext,
    ) -> PatientDataBundle:
        """Fetch all 5 authorized HIS categories with strict patient/encounter isolation."""
        categories: dict[HISCategory, HISCategoryResult] = {}
        sources: list[SourceRecord] = []

        for category in ALL_HIS_CATEGORIES:
            result, category_sources = await self._fetch_single_category(
                category=category,
                patient_id=patient_id,
                encounter_id=encounter_id,
                auth=auth,
            )
            categories[category] = result
            sources.extend(category_sources)

        return PatientDataBundle(
            patient_id=patient_id,
            encounter_id=encounter_id,
            fetched_at=datetime.now(UTC),
            categories=categories,
            sources=sources,
        )

    async def _fetch_single_category(
        self,
        *,
        category: HISCategory,
        patient_id: str,
        encounter_id: str,
        auth: AuthContext,
    ) -> tuple[HISCategoryResult, list[SourceRecord]]:
        http_status, raw_body = await self._call_with_retries(
            category=category,
            patient_id=patient_id,
            encounter_id=encounter_id,
            auth=auth,
        )

        # Layer 1: Transport & Auth checkpoint
        if http_status == 401:
            raise HISAuthError(
                f"Upstream HIS authentication failed for category '{category}'",
                details={"category": category, "upstream_body": raw_body},
            )
        if http_status == 403:
            raise FDIMError(
                InternalErrorCode.PATIENT_SCOPE_MISMATCH,
                f"Upstream HIS authorization forbidden for category '{category}'",
                details={"category": category, "patient_id": patient_id},
            )
        if http_status != 200:
            return (
                HISCategoryResult(
                    category=category,
                    data_status="unknown",
                    status_reason=f"Upstream HTTP status {http_status} after retries",
                    error_code=InternalErrorCode.DATA_UNAVAILABLE.value,
                    records=[],
                ),
                [],
            )

        # Layer 2: Business status, envelope schema, and ownership isolation checkpoint
        try:
            envelope = UpstreamHISEnvelope.model_validate(raw_body)
        except ValidationError as exc:
            return (
                HISCategoryResult(
                    category=category,
                    data_status="unknown",
                    status_reason=(
                        f"Envelope schema validation failed: {exc.error_count()} error(s)"
                    ),
                    error_code=InternalErrorCode.OUTPUT_SCHEMA_INVALID.value,
                    records=[],
                ),
                [],
            )

        if envelope.category != category:
            return (
                HISCategoryResult(
                    category=category,
                    data_status="unknown",
                    status_reason=(
                        f"Envelope category mismatch: expected {category}, got {envelope.category}"
                    ),
                    error_code=InternalErrorCode.OUTPUT_SCHEMA_INVALID.value,
                    fetched_at=envelope.fetched_at,
                    records=[],
                ),
                [],
            )

        self._assert_ownership(
            expected_patient_id=patient_id,
            expected_encounter_id=encounter_id,
            actual_patient_id=envelope.patient_id,
            actual_encounter_id=envelope.encounter_id,
            category=category,
            scope="envelope",
        )

        if envelope.query_status != "completed":
            reason = envelope.error_message or f"Upstream query_status={envelope.query_status}"
            return (
                HISCategoryResult(
                    category=category,
                    data_status="unknown",
                    status_reason=redact_text(reason),
                    error_code=InternalErrorCode.DATA_UNAVAILABLE.value,
                    fetched_at=envelope.fetched_at,
                    records=[],
                ),
                [],
            )

        # Layer 2b: Typed record validation + per-record ownership isolation
        record_cls = _RECORD_SCHEMA_BY_CATEGORY[category]
        validated_records: list[Any] = []
        for idx, raw_record in enumerate(envelope.records):
            try:
                typed_record = record_cls.model_validate(raw_record)
            except ValidationError as exc:
                return (
                    HISCategoryResult(
                        category=category,
                        data_status="unknown",
                        status_reason=(
                            f"Record[{idx}] schema validation failed: {exc.error_count()} error(s)"
                        ),
                        error_code=InternalErrorCode.OUTPUT_SCHEMA_INVALID.value,
                        fetched_at=envelope.fetched_at,
                        records=[],
                    ),
                    [],
                )

            actual_enc = getattr(typed_record, "encounter_id", None)
            self._assert_ownership(
                expected_patient_id=patient_id,
                expected_encounter_id=encounter_id,
                actual_patient_id=typed_record.patient_id,
                actual_encounter_id=actual_enc,
                category=category,
                scope=f"record:{typed_record.record_id}",
            )
            validated_records.append(typed_record)

        # Layer 3: Existence checkpoint (strictly distinguish absent vs present)
        if not validated_records:
            return (
                HISCategoryResult(
                    category=category,
                    data_status="absent",
                    status_reason="Upstream query completed with zero records",
                    error_code=None,
                    fetched_at=envelope.fetched_at,
                    records=[],
                ),
                [],
            )

        built_sources = [
            _build_source_record(
                category=category,
                record=rec,
                patient_id=patient_id,
                encounter_id=encounter_id,
            )
            for rec in validated_records
        ]
        return (
            HISCategoryResult(
                category=category,
                data_status="present",
                status_reason=None,
                error_code=None,
                fetched_at=envelope.fetched_at,
                records=[rec.model_dump(mode="json") for rec in validated_records],
            ),
            built_sources,
        )

    async def _call_with_retries(
        self,
        *,
        category: HISCategory,
        patient_id: str,
        encounter_id: str,
        auth: AuthContext,
    ) -> tuple[int, dict[str, Any]]:
        attempts = self._max_transport_retries + 1
        last_status = 503
        last_body: dict[str, Any] = {}

        for attempt in range(1, attempts + 1):
            try:
                status_code, body = await self._client.fetch_category(
                    category=category,
                    patient_id=patient_id,
                    encounter_id=encounter_id,
                    auth=auth,
                )
            except (TimeoutError, ConnectionError, OSError) as exc:
                last_status = 503
                last_body = {"error": redact_text(str(exc))}
                if attempt < attempts and self._retry_backoff_seconds > 0:
                    await asyncio.sleep(self._retry_backoff_seconds * attempt)
                continue

            if status_code in {401, 403} or status_code == 200:
                return status_code, body

            last_status = status_code
            last_body = body
            if status_code in {429, 500, 502, 503, 504} and attempt < attempts:
                if self._retry_backoff_seconds > 0:
                    await asyncio.sleep(self._retry_backoff_seconds * attempt)
                continue
            return status_code, body

        return last_status, last_body

    @staticmethod
    def _assert_ownership(
        *,
        expected_patient_id: str,
        expected_encounter_id: str,
        actual_patient_id: str,
        actual_encounter_id: str | None,
        category: HISCategory,
        scope: str,
    ) -> None:
        if actual_patient_id != expected_patient_id:
            raise FDIMError(
                InternalErrorCode.PATIENT_SCOPE_MISMATCH,
                f"Patient ID mismatch in {category} ({scope})",
                details={
                    "category": category,
                    "scope": scope,
                    "expected_patient_id": expected_patient_id,
                    "actual_patient_id": actual_patient_id,
                },
            )
        if category != "patient_demographics" and actual_encounter_id != expected_encounter_id:
            raise FDIMError(
                InternalErrorCode.PATIENT_SCOPE_MISMATCH,
                f"Encounter ID mismatch in {category} ({scope})",
                details={
                    "category": category,
                    "scope": scope,
                    "expected_encounter_id": expected_encounter_id,
                    "actual_encounter_id": actual_encounter_id,
                },
            )

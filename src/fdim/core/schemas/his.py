"""HIS upstream API & three-layer checkpoint data contracts (contracts.md §1)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

HISCategory = Literal[
    "patient_demographics",
    "encounter_info",
    "structured_clinical_data",
    "clinical_documents",
    "latest_outpatient_record",
]

UpstreamQueryStatus = Literal["completed", "failed", "partial", "timeout"]
DataStatus = Literal["present", "absent", "unknown"]
StructuredSubtype = Literal["lab", "vital", "diagnosis", "order", "exam_report"]
AbnormalFlag = Literal["H", "L", "N", "unknown"]
DiagnosisStatus = Literal["confirmed", "suspected", "ruled_out"]
DocumentType = Literal[
    "admission_note",
    "progress_note",
    "operation_note",
    "consultation_note",
    "discharge_note",
]


class StrictModel(BaseModel):
    """Base Pydantic v2 model forbidding unknown extra fields."""

    model_config = ConfigDict(extra="forbid")


class UpstreamHISEnvelope(StrictModel):
    """Simulated upstream data-team response envelope for all 5 HIS endpoints."""

    request_id: str
    patient_id: str
    encounter_id: str | None = None
    category: HISCategory
    query_status: UpstreamQueryStatus
    error_code: str | None = None
    error_message: str | None = None
    fetched_at: datetime
    records: list[dict[str, Any]] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_encounter_id_presence(self) -> UpstreamHISEnvelope:
        if self.category != "patient_demographics" and not self.encounter_id:
            raise ValueError(f"encounter_id is required for HIS category '{self.category}'")
        return self


class PatientDemographicsRecord(StrictModel):
    """Category 1: patient demographics record."""

    record_id: str
    patient_id: str
    sex: Literal["M", "F", "U"]
    age_years: int = Field(ge=0, le=150)
    ethnicity: str | None = None
    blood_type: str | None = None
    smoking_history: str | None = None
    allergies: list[str] = Field(default_factory=list)


class EncounterInfoRecord(StrictModel):
    """Category 2: current inpatient encounter info record."""

    record_id: str
    patient_id: str
    encounter_id: str
    admission_time: datetime
    department: str
    attending_physician: str | None = None
    chief_complaint: str | None = None
    admission_diagnosis: str | None = None


class StructuredClinicalRecord(StrictModel):
    """Category 3: structured lab, vital, diagnosis, order, or exam report text record."""

    record_id: str
    patient_id: str
    encounter_id: str
    subtype: StructuredSubtype
    item_name: str
    event_time: datetime | None = None
    recorded_at: datetime

    # lab / vital fields
    value: str | None = None
    unit: str | None = None
    reference_range: str | None = None
    abnormal_flag: AbnormalFlag | None = None

    # diagnosis fields
    icd_code: str | None = None
    diagnosis_text: str | None = None
    diagnosis_status: DiagnosisStatus | None = None

    # order fields
    order_type: str | None = None
    drug_or_item: str | None = None
    dosage: str | None = None
    frequency: str | None = None
    status: str | None = None

    # exam_report fields (text findings/impression only, no raw DICOM)
    modality: str | None = None
    findings: str | None = None
    impression: str | None = None


class ClinicalDocumentRecord(StrictModel):
    """Category 4: unstructured clinical document text record."""

    record_id: str
    patient_id: str
    encounter_id: str
    doc_type: DocumentType
    title: str
    content: str
    event_time: datetime | None = None
    recorded_at: datetime


class LatestOutpatientRecord(StrictModel):
    """Category 5: latest pre-admission outpatient record (never prior inpatient)."""

    record_id: str
    patient_id: str
    encounter_id: str
    outpatient_visit_id: str
    visit_time: datetime
    department: str
    chief_complaint: str | None = None
    outpatient_diagnoses: list[str] = Field(default_factory=list)
    exam_summaries: list[str] = Field(default_factory=list)
    prescriptions: list[str] = Field(default_factory=list)
    note_text: str | None = None


class SourceRecord(StrictModel):
    """Backend-bound patient source record with deterministic SRC:{category}:{record_id}."""

    source_id: str
    category: HISCategory
    record_id: str
    patient_id: str
    encounter_id: str
    title: str
    raw_text: str
    event_time: datetime | None = None
    recorded_at: datetime | None = None


class HISCategoryResult(StrictModel):
    """Normalized result for one HIS category after three-layer checkpoint evaluation."""

    category: HISCategory
    data_status: DataStatus
    status_reason: str | None = None
    error_code: str | None = None
    fetched_at: datetime | None = None
    records: list[dict[str, Any]] = Field(default_factory=list)


class PatientDataBundle(StrictModel):
    """Aggregated authorized patient dataset bound strictly to patient_id + encounter_id."""

    patient_id: str
    encounter_id: str
    fetched_at: datetime
    categories: dict[HISCategory, HISCategoryResult]
    sources: list[SourceRecord] = Field(default_factory=list)

"""M1 v2 frozen clinical fact contracts (contracts.md §2)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field

from fdim.core.schemas.his import SourceRecord, StrictModel

FactType = Literal[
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
]

Assertion = Literal["positive", "negative", "suspected", "unknown"]
Temporality = Literal["current", "historical", "unknown"]
ExtractionPath = Literal["code_mapped", "llm_extracted"]


class PatientProfile(StrictModel):
    """Normalized patient demographic profile."""

    patient_id: str
    sex: Literal["M", "F", "U"] = "U"
    age_years: int | None = Field(default=None, ge=0, le=150)
    ethnicity: str | None = None
    blood_type: str | None = None
    smoking_history: str | None = None
    allergies: list[str] = Field(default_factory=list)


class EncounterSummary(StrictModel):
    """Encounter metadata distinguishing current inpatient vs latest outpatient."""

    encounter_id: str
    encounter_kind: Literal["inpatient_current", "outpatient_latest"]
    department: str
    timestamp: datetime
    chief_complaint: str | None = None
    summary: str | None = None


class ClinicalFact(StrictModel):
    """Unified clinical fact with strict temporality, assertion, and source binding."""

    fact_id: str
    patient_id: str
    encounter_id: str
    fact_type: FactType
    name: str
    value: str | None = None
    unit: str | None = None
    reference_range: str | None = None
    assertion: Assertion
    temporality: Temporality
    event_time: datetime | None = None
    recorded_at: datetime | None = None
    source_id: str
    quote: str
    extraction_path: ExtractionPath
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)


class CompactFactCandidate(StrictModel):
    """Compact LLM extraction candidate expanded and verified by deterministic backend code."""

    fact_type: FactType
    name: str
    value: str | None = None
    unit: str | None = None
    assertion: Assertion
    temporality: Temporality
    event_time: datetime | None = None
    quote: str


class CompactFactExtractionResponse(StrictModel):
    """Structured LLM response wrapper for M1 free-text extraction."""

    candidates: list[CompactFactCandidate] = Field(default_factory=list)


class M1ProcessingSummary(StrictModel):
    """Audit summary of M1 dual-path extraction and quote verification."""

    code_mapped_count: int = Field(default=0, ge=0)
    llm_extracted_count: int = Field(default=0, ge=0)
    rejected_quote_count: int = Field(default=0, ge=0)
    repaired_count: int = Field(default=0, ge=0)
    warnings: list[str] = Field(default_factory=list)


class ClinicalFactBundle(StrictModel):
    """Frozen 5-field top-level output of M1 clinical fact extraction."""

    patient_profile: PatientProfile
    encounters: list[EncounterSummary] = Field(default_factory=list)
    facts: list[ClinicalFact] = Field(default_factory=list)
    sources: list[SourceRecord] = Field(default_factory=list)
    processing: M1ProcessingSummary = Field(default_factory=M1ProcessingSummary)

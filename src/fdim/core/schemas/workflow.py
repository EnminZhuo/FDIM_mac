"""PER orchestrator, M3/M5/M6/M7 modules, Skills, and Harness contracts (contracts.md §3 & §4)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from fdim.core.schemas.facts import ClinicalFact
from fdim.core.schemas.his import DataStatus, HISCategory, StrictModel

ToolType = Literal["M3", "M6", "M7"]
TaskStatus = Literal["pending", "running", "completed", "failed", "skipped"]
PriorityLevel = Literal["high", "medium", "low"]
ReplanDecisionType = Literal["continue", "update", "synthesize"]
M6ExitReason = Literal["sufficient", "max_rounds", "no_progress", "budget_exhausted"]
TrimStep = Literal["drop_examples", "deduplicate_redundancy"]

REQUIRED_CONTEXT_SECTIONS: tuple[str, ...] = (
    "instructions",
    "problem_and_patient",
    "procedures",
    "output_schema",
    "examples",
)


class SkillProblemCardCatalogItem(StrictModel):
    """Lightweight problem card index entry exposed to Plan stage only."""

    card_id: str
    title: str
    trigger_conditions: list[str] = Field(default_factory=list)
    required_data: list[str] = Field(default_factory=list)
    depends_on_cards: list[str] = Field(default_factory=list)


class SkillProblemCard(SkillProblemCardCatalogItem):
    """Full problem card content loaded progressively at Execute stage by card_id."""

    body_markdown: str
    version_hash: str


class ProblemItem(StrictModel):
    """Clinical problem identified during Plan stage."""

    problem_id: str
    title: str
    description: str
    priority: PriorityLevel = "medium"
    related_fact_ids: list[str] = Field(default_factory=list)
    matched_card_ids: list[str] = Field(default_factory=list)


class PlanTask(StrictModel):
    """Executable task node inside the PER dependency DAG."""

    task_id: str
    problem_id: str
    title: str
    tool_type: ToolType
    depends_on: list[str] = Field(default_factory=list)
    problem_card_ids: list[str] = Field(default_factory=list)
    fact_ids: list[str] = Field(default_factory=list)
    required: bool = True
    status: TaskStatus = "pending"


class PlanOutput(StrictModel):
    """Combined output of Plan (problem identification merged with task DAG)."""

    plan_revision: int = Field(default=1, ge=1)
    problem_set: list[ProblemItem] = Field(default_factory=list)
    tasks: list[PlanTask] = Field(default_factory=list)


class ReplanDecision(StrictModel):
    """Decision returned after every Receive step."""

    decision: ReplanDecisionType
    reason: str
    updated_tasks: list[PlanTask] | None = None
    drop_task_ids: list[str] = Field(default_factory=list)


class M6EvidenceChunk(StrictModel):
    """Medical guideline or literature chunk returned by M6 retrieval."""

    evidence_id: str
    doc_id: str
    doc_title: str
    section: str
    content: str
    applicability_conditions: list[str] = Field(default_factory=list)
    exceptions: list[str] = Field(default_factory=list)
    score: float = 0.0


class M6Input(StrictModel):
    """Input to M6 Agentic RAG retrieval sub-agent."""

    task_id: str
    clinical_question: str
    patient_context_summary: str
    department: str = "thoracic_surgery"
    max_rounds: int = Field(default=3, ge=1, le=3)
    max_queries_per_round: int = Field(default=2, ge=1, le=2)
    top_k: int = Field(default=5, ge=1)


class M6Output(StrictModel):
    """Structured output of M6 Agentic RAG sub-agent."""

    task_id: str
    queries_executed: list[str] = Field(default_factory=list)
    rounds_used: int = Field(ge=1, le=3)
    exit_reason: M6ExitReason
    answer: str
    evidence_chunks: list[M6EvidenceChunk] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    applicability_notes: str
    unresolved_gaps: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_evidence_ids_consistency(self) -> M6Output:
        chunk_ids = [chunk.evidence_id for chunk in self.evidence_chunks]
        if self.evidence_ids != chunk_ids:
            raise ValueError("evidence_ids must match evidence_chunks order and IDs exactly")
        return self


class M7Input(StrictModel):
    """Reserved imaging model input contract (Phase 1 stub)."""

    task_id: str
    patient_id: str
    encounter_id: str
    study_ref: str | None = None
    clinical_question: str


class M7Output(StrictModel):
    """Reserved imaging model stub output contract."""

    task_id: str
    status: Literal["not_implemented_stub"] = "not_implemented_stub"
    message: str
    findings: list[str] = Field(default_factory=list)


class M3Output(StrictModel):
    """Structured diagnostic analysis output for a single PER task."""

    task_id: str
    problem_id: str
    assessment: str
    diagnostic_hypotheses: list[str] = Field(default_factory=list)
    supporting_refs: list[str] = Field(default_factory=list)
    contradicting_refs: list[str] = Field(default_factory=list)
    missing_items: list[str] = Field(default_factory=list)
    needs_rag: bool = False
    rag_query_hint: str | None = None


class M3Input(StrictModel):
    """Isolated task input assembled by Harness for M3 diagnostic analysis."""

    task_id: str
    problem: ProblemItem
    facts: list[ClinicalFact] = Field(default_factory=list)
    upstream_outputs: list[M3Output | M6Output | M7Output] = Field(default_factory=list)
    problem_cards: list[SkillProblemCard] = Field(default_factory=list)
    category_statuses: dict[HISCategory, DataStatus] = Field(default_factory=dict)


class HarnessContextPacket(StrictModel):
    """Five-section context payload with 120K byte budget audit metadata."""

    sections: dict[str, str]
    max_bytes: int = Field(default=120_000, gt=0)
    original_bytes: int = Field(ge=0)
    final_bytes: int = Field(ge=0)
    trimmed_steps: list[TrimStep] = Field(default_factory=list)
    skills_version_hash: str

    @model_validator(mode="after")
    def validate_five_sections(self) -> HarnessContextPacket:
        expected = set(REQUIRED_CONTEXT_SECTIONS)
        actual = set(self.sections.keys())
        if actual != expected:
            raise ValueError(f"sections must contain exact 5 keys {expected}, got {actual}")
        return self


class DraftProblemItem(StrictModel):
    """Problem summary row inside the 7-section diagnostic draft."""

    problem_id: str
    title: str
    status_summary: str
    ref_ids: list[str] = Field(default_factory=list)


class DiagnosticReferenceItem(StrictModel):
    """Diagnostic reference hypothesis inside the 7-section draft."""

    diagnosis_name: str
    likelihood: Literal["primary", "differential", "to_rule_out"]
    rationale: str
    ref_ids: list[str] = Field(default_factory=list)


class EvidenceClaimItem(StrictModel):
    """Supporting or contradicting evidence claim backed by verified ref_ids."""

    claim: str
    ref_ids: list[str] = Field(default_factory=list)


class MissingInfoItem(StrictModel):
    """Explicit missing data, upstream failure, or unresolved evidence gap item."""

    item: str
    reason: Literal["data_absent", "data_unknown", "evidence_gap", "clinical_followup"]
    details: str


class DraftSourceItem(StrictModel):
    """Verified source citation listed in the 7th section of DiagnosticDraft."""

    ref_id: str
    source_type: Literal["patient_record", "medical_evidence"]
    title: str
    excerpt: str


class DiagnosticDraft(StrictModel):
    """Fixed 7-section clinical diagnostic assistant draft (contracts.md §4.1)."""

    summary: str
    main_problems: list[DraftProblemItem]
    diagnostic_references: list[DiagnosticReferenceItem]
    supporting_evidence: list[EvidenceClaimItem]
    contradicting_evidence: list[EvidenceClaimItem]
    missing_information: list[MissingInfoItem]
    sources: list[DraftSourceItem]

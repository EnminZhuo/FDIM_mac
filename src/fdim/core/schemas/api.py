"""FastAPI HTTP, SSE, and read-only audit records contracts (contracts.md §5)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import Field

from fdim.core.errors import ExternalErrorCode
from fdim.core.schemas.his import DataStatus, HISCategory, StrictModel
from fdim.core.schemas.workflow import DiagnosticDraft

RunStatus = Literal["queued", "running", "completed", "failed", "interrupted"]
SSEEventType = Literal[
    "run_queued",
    "his_fetched",
    "m1_completed",
    "plan_created",
    "task_started",
    "task_completed",
    "replan_decided",
    "draft_published",
    "run_failed",
]


class AuthContext(StrictModel):
    """Sanitized workstation authentication context (never stores raw Bearer tokens)."""

    actor_id: str
    department_code: str
    request_id: str


class ApiResponse[T](StrictModel):
    """Uniform outer HTTP JSON envelope."""

    code: ExternalErrorCode
    message: str
    request_id: str
    data: T | None = None


class CreateDiagnosticRunRequest(StrictModel):
    """POST /api/v1/diagnostic-runs request payload."""

    patient_id: str = Field(min_length=1)
    encounter_id: str = Field(min_length=1)
    department: str = Field(default="thoracic_surgery", min_length=1)


class CreateDiagnosticRunResponse(StrictModel):
    """POST /api/v1/diagnostic-runs 202 Accepted payload."""

    run_id: str
    status: RunStatus = "queued"
    detail_url: str
    events_url: str
    record_url: str


class DiagnosticRunDetailResponse(StrictModel):
    """GET /api/v1/diagnostic-runs/{run_id} payload; draft stays None until publish gate passes."""

    run_id: str
    patient_id: str
    encounter_id: str
    status: RunStatus
    category_statuses: dict[HISCategory, DataStatus] = Field(default_factory=dict)
    draft: DiagnosticDraft | None = None
    error_code: str | None = None
    error_message: str | None = None


class SSEEvent(StrictModel):
    """Server-Sent Event payload for progress and post-commit draft_published readiness."""

    run_id: str
    event_type: SSEEventType
    timestamp: datetime
    step_execution_id: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class RunRecordSummary(StrictModel):
    """Summary row for GET /api/v1/records."""

    run_id: str
    patient_id: str
    encounter_id: str
    actor_id: str
    department: str
    status: RunStatus
    error_code: str | None = None
    created_at: datetime
    finished_at: datetime | None = None


class RunRecordDetail(RunRecordSummary):
    """Full run audit snapshot stored in agent_runs."""

    category_statuses: dict[str, str] = Field(default_factory=dict)
    his_snapshot: dict[str, Any] = Field(default_factory=dict)
    draft: dict[str, Any] | None = None
    error_message: str | None = None


class StepRecord(StrictModel):
    """Step-level lineage record stored in agent_steps."""

    step_execution_id: str
    run_id: str
    parent_step_id: str | None = None
    node_name: str
    task_id: str | None = None
    plan_revision: int | None = None
    input_refs: dict[str, Any] = Field(default_factory=dict)
    input_payload: dict[str, Any] = Field(default_factory=dict)
    output_payload: dict[str, Any] = Field(default_factory=dict)
    skills_version_hash: str | None = None
    model_version: str | None = None
    validation_results: dict[str, Any] = Field(default_factory=dict)
    status: str
    latency_ms: int | None = Field(default=None, ge=0)
    created_at: datetime


class UsageRecord(StrictModel):
    """Per-attempt LLM call record stored in agent_usage; missing tokens are strictly None."""

    usage_id: str
    run_id: str
    step_execution_id: str | None = None
    attempt_no: int = Field(ge=1)
    provider: str
    model_name: str
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    latency_ms: int = Field(ge=0)
    billing_basis: str | None = None
    status: str
    error_code: str | None = None
    created_at: datetime


class EvaluationRecord(StrictModel):
    """Evaluation run record stored in agent_evaluations."""

    eval_id: str
    dataset_name: str
    run_id: str | None = None
    eval_type: Literal["e2e", "m1", "m6", "per"]
    sample_details: list[dict[str, Any]] = Field(default_factory=list)
    summary_metrics: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class RecordsListResponse(StrictModel):
    """Paginated response for GET /api/v1/records."""

    items: list[RunRecordSummary] = Field(default_factory=list)
    total: int = Field(ge=0)


class RecordDetailResponse(StrictModel):
    """Full audit trace response for GET /api/v1/records/{run_id}."""

    run: RunRecordDetail
    steps: list[StepRecord] = Field(default_factory=list)
    usage: list[UsageRecord] = Field(default_factory=list)
    evaluations: list[EvaluationRecord] = Field(default_factory=list)


class HealthResponse(StrictModel):
    """GET /health payload."""

    status: Literal["ok"] = "ok"


class SeedCaseSummary(StrictModel):
    """Lightweight seed case metadata for local Vue 3 workbench selection."""

    case_id: str
    patient_id: str
    encounter_id: str
    description: str


class SeedCasesListResponse(StrictModel):
    """GET /api/v1/seed-cases response payload."""

    items: list[SeedCaseSummary] = Field(default_factory=list)

"""SQLAlchemy 2.0 dialect-neutral ORM models for the 4 audit tables (ADR-007)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    """Declarative base for dialect-neutral SQLite/PostgreSQL schema."""


class AgentRunORM(Base):
    """Task-level execution snapshot, category statuses, and published 7-section draft."""

    __tablename__ = "agent_runs"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    patient_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    encounter_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    actor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    department: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    category_statuses: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    his_snapshot: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    draft: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentStepORM(Base):
    """Step-level lineage record with parent link, Skills hash, and validation details."""

    __tablename__ = "agent_steps"

    step_execution_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("agent_runs.run_id", ondelete="CASCADE"), nullable=False, index=True
    )
    parent_step_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    node_name: Mapped[str] = mapped_column(String(64), nullable=False)
    task_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    plan_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    input_refs: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    input_payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    output_payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    skills_version_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    model_version: Mapped[str | None] = mapped_column(String(128), nullable=True)
    validation_results: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )


class AgentUsageORM(Base):
    """Per-attempt LLM call accounting; retries get distinct rows and missing tokens stay NULL."""

    __tablename__ = "agent_usage"

    usage_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("agent_runs.run_id", ondelete="CASCADE"), nullable=False, index=True
    )
    step_execution_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("agent_steps.step_execution_id", ondelete="SET NULL"), nullable=True
    )
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    billing_basis: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )


class AgentEvaluationORM(Base):
    """Offline and end-to-end evaluation metrics and sample-level TP/FP/FN audit table."""

    __tablename__ = "agent_evaluations"

    eval_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    dataset_name: Mapped[str] = mapped_column(String(128), nullable=False)
    run_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("agent_runs.run_id", ondelete="SET NULL"), nullable=True, index=True
    )
    eval_type: Mapped[str] = mapped_column(String(32), nullable=False)
    sample_details: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    summary_metrics: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )

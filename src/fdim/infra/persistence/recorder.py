"""TraceRecorder implementations: SQLAlchemyTraceRecorder (with redaction) & NoopTraceRecorder."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from fdim.core.errors import redact_text, sanitize_sensitive_data
from fdim.core.schemas.api import EvaluationRecord, RunStatus
from fdim.infra.persistence.models import (
    AgentEvaluationORM,
    AgentRunORM,
    AgentStepORM,
    AgentUsageORM,
)


class SQLAlchemyTraceRecorder:
    """Short-transaction 4-table TraceRecorder with mandatory credential redaction hook."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def record_run_start(
        self,
        *,
        run_id: str,
        patient_id: str,
        encounter_id: str,
        actor_id: str,
        department: str,
    ) -> None:
        async with self._session_factory() as session:
            existing = await session.get(AgentRunORM, run_id)
            if existing is None:
                session.add(
                    AgentRunORM(
                        run_id=run_id,
                        patient_id=patient_id,
                        encounter_id=encounter_id,
                        actor_id=redact_text(actor_id),
                        department=department,
                        status="queued",
                        category_statuses={},
                        his_snapshot={},
                        draft=None,
                        created_at=datetime.now(UTC),
                    )
                )
            await session.commit()

    async def record_run_update(
        self,
        *,
        run_id: str,
        status: RunStatus,
        category_statuses: dict[str, str] | None = None,
        his_snapshot: dict[str, Any] | None = None,
        draft: dict[str, Any] | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        async with self._session_factory() as session:
            row = await session.get(AgentRunORM, run_id)
            if row is None:
                return
            row.status = status
            if category_statuses is not None:
                row.category_statuses = sanitize_sensitive_data(category_statuses)
            if his_snapshot is not None:
                row.his_snapshot = sanitize_sensitive_data(his_snapshot)
            if draft is not None:
                row.draft = sanitize_sensitive_data(draft)
            if error_code is not None:
                row.error_code = error_code
            if error_message is not None:
                row.error_message = redact_text(error_message)
            if status in {"completed", "failed", "interrupted"}:
                row.finished_at = datetime.now(UTC)
            await session.commit()

    async def record_step(
        self,
        *,
        step_execution_id: str,
        run_id: str,
        node_name: str,
        status: str,
        parent_step_id: str | None = None,
        task_id: str | None = None,
        plan_revision: int | None = None,
        input_refs: dict[str, Any] | None = None,
        input_payload: dict[str, Any] | None = None,
        output_payload: dict[str, Any] | None = None,
        skills_version_hash: str | None = None,
        model_version: str | None = None,
        validation_results: dict[str, Any] | None = None,
        latency_ms: int | None = None,
    ) -> None:
        async with self._session_factory() as session:
            session.add(
                AgentStepORM(
                    step_execution_id=step_execution_id,
                    run_id=run_id,
                    parent_step_id=parent_step_id,
                    node_name=node_name,
                    task_id=task_id,
                    plan_revision=plan_revision,
                    input_refs=sanitize_sensitive_data(input_refs or {}),
                    input_payload=sanitize_sensitive_data(input_payload or {}),
                    output_payload=sanitize_sensitive_data(output_payload or {}),
                    skills_version_hash=skills_version_hash,
                    model_version=model_version,
                    validation_results=sanitize_sensitive_data(validation_results or {}),
                    status=status,
                    latency_ms=latency_ms,
                    created_at=datetime.now(UTC),
                )
            )
            await session.commit()

    async def record_usage(
        self,
        *,
        usage_id: str,
        run_id: str,
        attempt_no: int,
        provider: str,
        model_name: str,
        latency_ms: int,
        status: str,
        step_execution_id: str | None = None,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        total_tokens: int | None = None,
        billing_basis: str | None = None,
        error_code: str | None = None,
    ) -> None:
        async with self._session_factory() as session:
            session.add(
                AgentUsageORM(
                    usage_id=usage_id,
                    run_id=run_id,
                    step_execution_id=step_execution_id,
                    attempt_no=attempt_no,
                    provider=provider,
                    model_name=model_name,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                    latency_ms=latency_ms,
                    billing_basis=billing_basis,
                    status=status,
                    error_code=error_code,
                    created_at=datetime.now(UTC),
                )
            )
            await session.commit()

    async def record_evaluation(self, record: EvaluationRecord) -> None:
        async with self._session_factory() as session:
            session.add(
                AgentEvaluationORM(
                    eval_id=record.eval_id,
                    dataset_name=record.dataset_name,
                    run_id=record.run_id,
                    eval_type=record.eval_type,
                    sample_details=sanitize_sensitive_data(record.sample_details),
                    summary_metrics=sanitize_sensitive_data(record.summary_metrics),
                    created_at=record.created_at,
                )
            )
            await session.commit()


class NoopTraceRecorder:
    """In-memory no-op TraceRecorder for isolated unit tests."""

    async def record_run_start(self, **kwargs: Any) -> None:
        return None

    async def record_run_update(self, **kwargs: Any) -> None:
        return None

    async def record_step(self, **kwargs: Any) -> None:
        return None

    async def record_usage(self, **kwargs: Any) -> None:
        return None

    async def record_evaluation(self, record: EvaluationRecord) -> None:
        return None

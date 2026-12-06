"""Read/write repository for the 4 audit tables with filtered /records queries."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from fdim.core.schemas.api import (
    EvaluationRecord,
    RecordDetailResponse,
    RecordsListResponse,
    RunRecordDetail,
    RunRecordSummary,
    StepRecord,
    UsageRecord,
)
from fdim.infra.persistence.models import (
    AgentEvaluationORM,
    AgentRunORM,
    AgentStepORM,
    AgentUsageORM,
)


class PersistenceRepository:
    """Provides short-transaction read queries for API /diagnostic-runs and /records."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def get_run(self, run_id: str) -> RunRecordDetail | None:
        async with self._session_factory() as session:
            row = await session.get(AgentRunORM, run_id)
            if row is None:
                return None
            return self._to_run_detail(row)

    async def list_runs(
        self,
        *,
        patient_id: str | None = None,
        encounter_id: str | None = None,
        status: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> RecordsListResponse:
        async with self._session_factory() as session:
            filters = []
            if patient_id:
                filters.append(AgentRunORM.patient_id == patient_id)
            if encounter_id:
                filters.append(AgentRunORM.encounter_id == encounter_id)
            if status:
                filters.append(AgentRunORM.status == status)

            count_stmt = select(func.count(AgentRunORM.run_id))
            list_stmt = select(AgentRunORM).order_by(AgentRunORM.created_at.desc())
            for f in filters:
                count_stmt = count_stmt.where(f)
                list_stmt = list_stmt.where(f)

            total = int((await session.execute(count_stmt)).scalar_one())
            rows = (await session.execute(list_stmt.limit(limit).offset(offset))).scalars().all()
            items = [
                RunRecordSummary(
                    run_id=r.run_id,
                    patient_id=r.patient_id,
                    encounter_id=r.encounter_id,
                    actor_id=r.actor_id,
                    department=r.department,
                    status=r.status,  # type: ignore[arg-type]
                    error_code=r.error_code,
                    created_at=r.created_at,
                    finished_at=r.finished_at,
                )
                for r in rows
            ]
            return RecordsListResponse(items=items, total=total)

    async def get_record_detail(self, run_id: str) -> RecordDetailResponse | None:
        async with self._session_factory() as session:
            run_row = await session.get(AgentRunORM, run_id)
            if run_row is None:
                return None

            steps_rows = (
                (
                    await session.execute(
                        select(AgentStepORM)
                        .where(AgentStepORM.run_id == run_id)
                        .order_by(AgentStepORM.created_at.asc())
                    )
                )
                .scalars()
                .all()
            )
            usage_rows = (
                (
                    await session.execute(
                        select(AgentUsageORM)
                        .where(AgentUsageORM.run_id == run_id)
                        .order_by(AgentUsageORM.created_at.asc(), AgentUsageORM.attempt_no.asc())
                    )
                )
                .scalars()
                .all()
            )
            eval_rows = (
                (
                    await session.execute(
                        select(AgentEvaluationORM)
                        .where(AgentEvaluationORM.run_id == run_id)
                        .order_by(AgentEvaluationORM.created_at.asc())
                    )
                )
                .scalars()
                .all()
            )

            return RecordDetailResponse(
                run=self._to_run_detail(run_row),
                steps=[
                    StepRecord(
                        step_execution_id=s.step_execution_id,
                        run_id=s.run_id,
                        parent_step_id=s.parent_step_id,
                        node_name=s.node_name,
                        task_id=s.task_id,
                        plan_revision=s.plan_revision,
                        input_refs=s.input_refs,
                        input_payload=s.input_payload,
                        output_payload=s.output_payload,
                        skills_version_hash=s.skills_version_hash,
                        model_version=s.model_version,
                        validation_results=s.validation_results,
                        status=s.status,
                        latency_ms=s.latency_ms,
                        created_at=s.created_at,
                    )
                    for s in steps_rows
                ],
                usage=[
                    UsageRecord(
                        usage_id=u.usage_id,
                        run_id=u.run_id,
                        step_execution_id=u.step_execution_id,
                        attempt_no=u.attempt_no,
                        provider=u.provider,
                        model_name=u.model_name,
                        prompt_tokens=u.prompt_tokens,
                        completion_tokens=u.completion_tokens,
                        total_tokens=u.total_tokens,
                        latency_ms=u.latency_ms,
                        billing_basis=u.billing_basis,
                        status=u.status,
                        error_code=u.error_code,
                        created_at=u.created_at,
                    )
                    for u in usage_rows
                ],
                evaluations=[
                    EvaluationRecord(
                        eval_id=e.eval_id,
                        dataset_name=e.dataset_name,
                        run_id=e.run_id,
                        eval_type=e.eval_type,  # type: ignore[arg-type]
                        sample_details=e.sample_details,
                        summary_metrics=e.summary_metrics,
                        created_at=e.created_at,
                    )
                    for e in eval_rows
                ],
            )

    async def list_evaluations(self, *, dataset_name: str | None = None) -> list[EvaluationRecord]:
        async with self._session_factory() as session:
            stmt = select(AgentEvaluationORM).order_by(AgentEvaluationORM.created_at.desc())
            if dataset_name:
                stmt = stmt.where(AgentEvaluationORM.dataset_name == dataset_name)
            rows = (await session.execute(stmt)).scalars().all()
            return [
                EvaluationRecord(
                    eval_id=e.eval_id,
                    dataset_name=e.dataset_name,
                    run_id=e.run_id,
                    eval_type=e.eval_type,  # type: ignore[arg-type]
                    sample_details=e.sample_details,
                    summary_metrics=e.summary_metrics,
                    created_at=e.created_at,
                )
                for e in rows
            ]

    @staticmethod
    def _to_run_detail(row: AgentRunORM) -> RunRecordDetail:
        return RunRecordDetail(
            run_id=row.run_id,
            patient_id=row.patient_id,
            encounter_id=row.encounter_id,
            actor_id=row.actor_id,
            department=row.department,
            status=row.status,  # type: ignore[arg-type]
            category_statuses=dict(row.category_statuses or {}),
            his_snapshot=dict(row.his_snapshot or {}),
            draft=row.draft,
            error_code=row.error_code,
            error_message=row.error_message,
            created_at=row.created_at,
            finished_at=row.finished_at,
        )

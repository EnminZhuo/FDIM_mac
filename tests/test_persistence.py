"""T10 acceptance tests: Alembic migration, 4-table audit lineage, null tokens, redaction."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from alembic import command
from alembic.config import Config

from fdim.core.config import PROJECT_ROOT
from fdim.core.schemas.api import EvaluationRecord
from fdim.infra.persistence.database import DatabaseManager
from fdim.infra.persistence.recorder import SQLAlchemyTraceRecorder
from fdim.infra.persistence.repository import PersistenceRepository


def test_alembic_upgrade_head_creates_four_dialect_neutral_tables(tmp_path: Path) -> None:
    """Alembic upgrade head must create all 4 tables cleanly on SQLite."""
    db_file = tmp_path / "alembic_test.db"
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")

    command.upgrade(cfg, "head")

    conn = sqlite3.connect(db_file)
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    conn.close()
    assert {"agent_runs", "agent_steps", "agent_usage", "agent_evaluations"}.issubset(tables)


async def test_four_table_lineage_null_tokens_retries_and_redaction(tmp_path: Path) -> None:
    """TraceRecorder writes lineage, distinct retry rows with NULL tokens, and redacts secrets."""
    db_file = tmp_path / "trace_test.db"
    db = DatabaseManager(f"sqlite+aiosqlite:///{db_file}")
    await db.create_tables()

    try:
        recorder = SQLAlchemyTraceRecorder(db.session_factory)
        repo = PersistenceRepository(db.session_factory)

        secret = "sk-super-secret-token-xyz987"
        await recorder.record_run_start(
            run_id="RUN-100",
            patient_id="PAT-THX-001",
            encounter_id="ENC-THX-2026-001",
            actor_id="DOC-01",
            department="thoracic_surgery",
        )
        await recorder.record_step(
            step_execution_id="STEP-01",
            run_id="RUN-100",
            node_name="per_plan",
            status="completed",
            plan_revision=1,
            input_refs={"fact_ids": ["FACT-0001"]},
            input_payload={"Authorization": f"Bearer {secret}", "patient_id": "PAT-THX-001"},
            output_payload={"tasks": ["TASK-01"]},
            skills_version_hash="sha256-abc",
            model_version="mock-v1",
            validation_results={"dag_acyclic": True},
            latency_ms=15,
        )
        await recorder.record_step(
            step_execution_id="STEP-02",
            run_id="RUN-100",
            parent_step_id="STEP-01",
            node_name="m5_synthesize",
            task_id="M5",
            plan_revision=1,
            validation_results={"allowed_refs_valid": False, "invalid_refs": ["NCI-TET"]},
            status="blocked",
            latency_ms=20,
        )
        # Attempt 1 failed retry, Attempt 2 succeeded with missing token counts (strictly None)
        await recorder.record_usage(
            usage_id="USG-01",
            run_id="RUN-100",
            step_execution_id="STEP-01",
            attempt_no=1,
            provider="openai_compatible",
            model_name="deepseek",
            latency_ms=120,
            status="timeout",
            error_code="MODEL_TIMEOUT",
        )
        await recorder.record_usage(
            usage_id="USG-02",
            run_id="RUN-100",
            step_execution_id="STEP-01",
            attempt_no=2,
            provider="openai_compatible",
            model_name="deepseek",
            prompt_tokens=None,
            completion_tokens=None,
            total_tokens=None,
            latency_ms=85,
            status="succeeded",
        )
        await recorder.record_run_update(
            run_id="RUN-100",
            status="interrupted",
            error_code="M5_INVALID_SOURCE_REFERENCE",
            error_message=f"Blocked with Bearer {secret}",
        )
        await recorder.record_evaluation(
            EvaluationRecord(
                eval_id="EVAL-01",
                dataset_name="thoracic_seed_v1",
                run_id="RUN-100",
                eval_type="e2e",
                sample_details=[{"case_id": "CASE-THX-001", "tp": 4, "fp": 0, "fn": 0}],
                summary_metrics={"step_coverage": 0.95},
                created_at=datetime.now(UTC),
            )
        )

        detail = await repo.get_record_detail("RUN-100")
        assert detail is not None
        assert detail.run.status == "interrupted"
        assert detail.run.draft is None
        assert secret not in str(detail.model_dump())
        assert detail.steps[0].input_payload["Authorization"] == "[REDACTED]"
        assert detail.steps[1].parent_step_id == "STEP-01"
        assert detail.steps[1].validation_results["invalid_refs"] == ["NCI-TET"]
        assert len(detail.usage) == 2
        assert detail.usage[0].attempt_no == 1
        assert detail.usage[1].attempt_no == 2
        assert detail.usage[1].prompt_tokens is None
        assert detail.usage[1].total_tokens is None
        assert len(detail.evaluations) == 1

        listed = await repo.list_runs(patient_id="PAT-THX-001", status="interrupted")
        assert listed.total == 1
        assert listed.items[0].run_id == "RUN-100"
    finally:
        await db.dispose()

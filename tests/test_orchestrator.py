"""T11 acceptance tests: LangGraph PER orchestrator full workflow, DAG guards, and 4-table trace."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from fdim.core.config import PROJECT_ROOT
from fdim.core.errors import InternalErrorCode
from fdim.core.schemas.api import AuthContext, SSEEvent
from fdim.core.schemas.workflow import (
    DiagnosticDraft,
    DiagnosticReferenceItem,
    DraftProblemItem,
    DraftSourceItem,
    EvidenceClaimItem,
    PlanOutput,
    PlanTask,
    ProblemItem,
    ReplanDecision,
)
from fdim.domain.harness import ContextHarness
from fdim.domain.his import HISDataFetcher
from fdim.domain.m1 import M1FactExtractor
from fdim.domain.m3 import M3DiagnosticAnalyzer
from fdim.domain.m5 import M5DraftSynthesizer
from fdim.domain.m6_rag import HybridMedicalRetriever, M6AgenticRAG
from fdim.domain.m7_stub import M7ImagingStub
from fdim.domain.orchestrator import PEROrchestrator
from fdim.domain.skills import SkillsRegistry
from fdim.infra.his_client import SeedMockHISClient
from fdim.infra.llm import DeterministicMockLLM
from fdim.infra.persistence.database import DatabaseManager
from fdim.infra.persistence.recorder import SQLAlchemyTraceRecorder
from fdim.infra.persistence.repository import PersistenceRepository
from fdim.infra.retrieval import (
    LocalHashEmbedder,
    LocalLexicalReranker,
    load_seed_guideline_chunks,
)


def _auth() -> AuthContext:
    return AuthContext(
        actor_id="DOC-THX-01",
        department_code="THORACIC_SURGERY",
        request_id="req-per-001",
    )


async def _build_stack(
    tmp_path: Path,
    llm: DeterministicMockLLM | None = None,
) -> tuple[PEROrchestrator, PersistenceRepository, DatabaseManager, DeterministicMockLLM]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'per_test.db'}")
    await db.create_tables()
    mock_llm = llm or DeterministicMockLLM()
    skills = SkillsRegistry(PROJECT_ROOT / "skills")
    harness = ContextHarness(skills=skills)
    his_client = SeedMockHISClient(PROJECT_ROOT / "data" / "seed" / "cases")
    retriever = HybridMedicalRetriever(
        chunks=load_seed_guideline_chunks(),
        embedder=LocalHashEmbedder(),
        reranker=LocalLexicalReranker(),
    )
    orch = PEROrchestrator(
        his_fetcher=HISDataFetcher(client=his_client, retry_backoff_seconds=0.0),
        m1_extractor=M1FactExtractor(llm=mock_llm),
        m3_analyzer=M3DiagnosticAnalyzer(llm=mock_llm, harness=harness),
        m5_synthesizer=M5DraftSynthesizer(llm=mock_llm, harness=harness),
        m6_rag=M6AgenticRAG(llm=mock_llm, retriever=retriever),
        m7_stub=M7ImagingStub(),
        harness=harness,
        skills=skills,
        llm=mock_llm,
        recorder=SQLAlchemyTraceRecorder(db.session_factory),
    )
    return orch, PersistenceRepository(db.session_factory), db, mock_llm


@pytest.mark.parametrize(
    ("patient_id", "encounter_id", "expected_absent", "expected_unknown"),
    [
        ("PAT-THX-001", "ENC-THX-2026-001", None, None),
        ("PAT-THX-002", "ENC-THX-2026-002", None, None),
        ("PAT-THX-003", "ENC-THX-2026-003", "latest_outpatient_record", None),
        ("PAT-THX-004", "ENC-THX-2026-004", None, "structured_clinical_data"),
    ],
)
async def test_per_orchestrator_runs_all_four_seed_cases_end_to_end(
    tmp_path: Path,
    patient_id: str,
    encounter_id: str,
    expected_absent: str | None,
    expected_unknown: str | None,
) -> None:
    """All 4 seed cases complete PER -> M5 -> 4-table audit with exact dependency ordering."""
    orch, repo, db, _ = await _build_stack(tmp_path)
    events: list[SSEEvent] = []
    try:
        res = await orch.run(
            run_id=f"RUN-{patient_id}",
            patient_id=patient_id,
            encounter_id=encounter_id,
            auth=_auth(),
            on_event=events.append,
        )
        assert res.status == "completed"
        assert res.draft is not None
        assert len(res.draft.sources) > 0
        assert events[-1].event_type == "draft_published"

        if patient_id == "PAT-THX-002":
            # Dual-lesion topological order: TASK-04 MUST run strictly after TASK-01, 02, 03
            assert res.execution_order[-1] == "TASK-04"
            assert set(res.execution_order[:3]) == {"TASK-01", "TASK-02", "TASK-03"}
        if expected_absent:
            assert res.category_statuses[expected_absent] == "absent"  # type: ignore[index]
            assert any(m.reason == "data_absent" for m in res.draft.missing_information)
        if expected_unknown:
            assert res.category_statuses[expected_unknown] == "unknown"  # type: ignore[index]
            assert any(m.reason == "data_unknown" for m in res.draft.missing_information)

        record = await repo.get_record_detail(f"RUN-{patient_id}")
        assert record is not None
        assert record.run.status == "completed"
        assert record.run.draft is not None
        assert len(record.steps) >= 5
        assert len(record.usage) >= 3
    finally:
        await db.dispose()


async def test_per_blocks_cyclic_dag_after_repair_and_rejects_premature_synthesize(
    tmp_path: Path,
) -> None:
    """Cyclic DAG fails cleanly with DEPENDENCY_CYCLE; premature synthesize is rejected by code."""
    # 1. Persistent cyclic DAG
    cyclic_plan = PlanOutput(
        plan_revision=1,
        problem_set=[ProblemItem(problem_id="P1", title="环测试", description="环测试")],
        tasks=[
            PlanTask(task_id="T1", problem_id="P1", title="T1", tool_type="M3", depends_on=["T2"]),
            PlanTask(task_id="T2", problem_id="P1", title="T2", tool_type="M3", depends_on=["T1"]),
        ],
    )
    llm_cycle = DeterministicMockLLM()
    llm_cycle.inject_response("per_plan", cyclic_plan)
    llm_cycle.inject_response("per_plan_repair", cyclic_plan)
    orch_c, repo_c, db_c, _ = await _build_stack(tmp_path / "cycle", llm=llm_cycle)
    try:
        res_c = await orch_c.run(
            run_id="RUN-CYCLE",
            patient_id="PAT-THX-001",
            encounter_id="ENC-THX-2026-001",
            auth=_auth(),
        )
        assert res_c.status == "failed"
        assert res_c.error_code == InternalErrorCode.DEPENDENCY_CYCLE.value
        assert res_c.draft is None
        rec = await repo_c.get_record_detail("RUN-CYCLE")
        assert rec is not None and rec.run.draft is None
    finally:
        await db_c.dispose()

    # 2. Premature synthesize rejected by code gate -> completes remaining required tasks
    llm_premature = DeterministicMockLLM()
    llm_premature.inject_response(
        "per_replan",
        ReplanDecision(decision="synthesize", reason="尝试提前综合"),
    )
    orch_p, repo_p, db_p, _ = await _build_stack(tmp_path / "premature", llm=llm_premature)
    try:
        res_p = await orch_p.run(
            run_id="RUN-PREMATURE",
            patient_id="PAT-THX-001",
            encounter_id="ENC-THX-2026-001",
            auth=_auth(),
        )
        assert res_p.status == "completed"
        assert res_p.execution_order == ["TASK-01", "TASK-02"]
        rec_p = await repo_p.get_record_detail("RUN-PREMATURE")
        assert rec_p is not None
        assert any(
            s.validation_results.get("error_code")
            == InternalErrorCode.REPLAN_SYNTHESIZE_REJECTED.value
            for s in rec_p.steps
        )
    finally:
        await db_p.dispose()


async def test_per_replan_update_preserves_completed_outputs_and_m5_block_traces_in_db(
    tmp_path: Path,
) -> None:
    """Replan update keeps completed tasks; M5 invalid ref blocks publish and leaves DB trace."""
    bad_draft = DiagnosticDraft(
        summary="含越界引用草稿",
        main_problems=[
            DraftProblemItem(
                problem_id="PROB-01", title="肺结节", status_summary="待查", ref_ids=["NCI-TET"]
            )
        ],
        diagnostic_references=[
            DiagnosticReferenceItem(
                diagnosis_name="肺癌待排",
                likelihood="primary",
                rationale="依据",
                ref_ids=["NCI-TET"],
            )
        ],
        supporting_evidence=[EvidenceClaimItem(claim="依据", ref_ids=["NCI-TET"])],
        contradicting_evidence=[],
        missing_information=[],
        sources=[
            DraftSourceItem(
                ref_id="NCI-TET",
                source_type="medical_evidence",
                title="错误问题卡ID",
                excerpt="非证据",
            )
        ],
    )
    llm = DeterministicMockLLM()
    # First Replan triggers update adding optional M7 stub while preserving completed TASK-01
    llm.inject_response(
        "per_replan",
        ReplanDecision(
            decision="update",
            reason="新增预留M7影像核查并保留已完成TASK-01",
            updated_tasks=[
                PlanTask(
                    task_id="TASK-02",
                    problem_id="PROB-01",
                    title="综合评估肺结节",
                    tool_type="M3",
                    depends_on=["TASK-01"],
                ),
                PlanTask(
                    task_id="TASK-M7",
                    problem_id="PROB-01",
                    title="预留影像小模型核查",
                    tool_type="M7",
                    depends_on=["TASK-01"],
                    required=True,
                ),
            ],
        ),
    )
    llm.inject_response("m5_synthesize", bad_draft)
    llm.inject_response("m5_synthesize_repair", bad_draft)

    orch, repo, db, _ = await _build_stack(tmp_path, llm=llm)
    try:
        res = await orch.run(
            run_id="RUN-M5-BLOCK",
            patient_id="PAT-THX-001",
            encounter_id="ENC-THX-2026-001",
            auth=_auth(),
        )
        assert res.plan_revision == 2
        assert res.execution_order == ["TASK-01", "TASK-02", "TASK-M7"]
        assert res.status == "failed"
        assert res.error_code == InternalErrorCode.M5_INVALID_SOURCE_REFERENCE.value
        assert res.draft is None

        rec = await repo.get_record_detail("RUN-M5-BLOCK")
        assert rec is not None
        assert rec.run.draft is None
        blocked_steps = [s for s in rec.steps if s.node_name == "m5_synthesize"]
        assert len(blocked_steps) == 1
        assert blocked_steps[0].status == "blocked"
        assert "NCI-TET" in blocked_steps[0].validation_results["details"]["invalid_refs"]
    finally:
        await db.dispose()


def test_orchestrator_has_zero_infra_or_web_imports() -> None:
    """domain/orchestrator.py must never import sqlalchemy, fastapi, httpx, or fdim.infra."""
    orch_file = Path(__file__).resolve().parents[1] / "src" / "fdim" / "domain" / "orchestrator.py"
    tree = ast.parse(orch_file.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(
                ("fdim.infra", "fdim.api", "fastapi", "sqlalchemy", "httpx")
            )

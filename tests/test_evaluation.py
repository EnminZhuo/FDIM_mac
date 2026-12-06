"""T12 acceptance tests: offline evaluation metrics (proposal.md §4.1) & persistence."""

from __future__ import annotations

import ast
from pathlib import Path

from fdim.core.schemas.facts import ClinicalFact
from fdim.domain.evaluation import (
    EvaluationService,
    compute_fact_macro_f1_and_temporality_confusion,
    compute_problem_coverage,
    compute_redundant_tool_call_rate,
    compute_retrieval_hit_at_5_and_mrr,
    compute_step_coverage,
)
from fdim.infra.persistence.database import DatabaseManager
from fdim.infra.persistence.recorder import SQLAlchemyTraceRecorder
from fdim.infra.persistence.repository import PersistenceRepository


def _fact(
    fid: str,
    ftype: str,
    name: str,
    assertion: str = "positive",
    temporality: str = "current",
) -> ClinicalFact:
    return ClinicalFact(
        fact_id=fid,
        patient_id="PAT-1",
        encounter_id="ENC-1",
        fact_type=ftype,  # type: ignore[arg-type]
        name=name,
        assertion=assertion,  # type: ignore[arg-type]
        temporality=temporality,  # type: ignore[arg-type]
        source_id="SRC:clinical_documents:DOC-1",
        quote=name,
        extraction_path="llm_extracted",
    )


def test_core_evaluation_metrics_match_proposal_formulas() -> None:
    """Verify problem/step coverage, redundancy rate, Fact Macro-F1, confusion, Hit@5, MRR."""
    assert compute_problem_coverage({"P1", "P2", "P3"}, {"P1", "P2", "P3"}) == 1.0
    assert compute_step_coverage({"S1", "S2", "S3"}, {"S1", "S2", "S3", "S4"}) == 0.75
    assert compute_redundant_tool_call_rate(1, 10) == 0.1

    gold = [
        _fact("F1", "symptom", "胸痛", "negative", "current"),
        _fact("F2", "imaging_finding", "右肺结节", "positive", "current"),
        _fact("F3", "imaging_finding", "既往CT结节", "positive", "historical"),
    ]
    pred = [
        _fact("F1", "symptom", "胸痛", "negative", "current"),
        _fact("F2", "imaging_finding", "右肺结节", "positive", "current"),
        # Intentionally confuse temporality on F3 (historical -> current)
        _fact("F3", "imaging_finding", "既往CT结节", "positive", "current"),
    ]
    fact_metrics = compute_fact_macro_f1_and_temporality_confusion(pred, gold)
    assert fact_metrics["tp"] == 2
    assert fact_metrics["fp"] == 1
    assert fact_metrics["fn"] == 1
    assert fact_metrics["macro_f1"] == 0.75
    assert fact_metrics["temporality_confusion_rate"] == round(1 / 3, 4)

    rag_metrics = compute_retrieval_hit_at_5_and_mrr(
        ranked_results=[
            ["EVD:A:1", "EVD:B:2", "EVD:C:3"],
            ["EVD:X:1", "EVD:Y:2", "EVD:Z:3"],
        ],
        relevant_sets=[{"EVD:A:1"}, {"EVD:Y:2"}],
    )
    assert rag_metrics["hit_rate_at_5"] == 1.0
    assert rag_metrics["mrr"] == 0.75


async def test_evaluation_service_persists_into_agent_evaluations(tmp_path: Path) -> None:
    """EvaluationService writes metrics via TraceRecorder protocol and reads back cleanly."""
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'eval.db'}")
    await db.create_tables()
    try:
        svc = EvaluationService(SQLAlchemyTraceRecorder(db.session_factory))
        saved = await svc.save_evaluation(
            dataset_name="thoracic_seed_4cases",
            eval_type="e2e",
            sample_details=[{"case_id": "CASE-THX-002", "tp": 4, "fp": 0, "fn": 0}],
            summary_metrics={
                "problem_coverage": 1.0,
                "step_coverage": 1.0,
                "redundant_tool_call_rate": 0.0,
            },
        )
        repo = PersistenceRepository(db.session_factory)
        rows = await repo.list_evaluations(dataset_name="thoracic_seed_4cases")
        assert len(rows) == 1
        assert rows[0].eval_id == saved.eval_id
        assert rows[0].summary_metrics["step_coverage"] == 1.0
    finally:
        await db.dispose()


def test_domain_evaluation_has_zero_infra_imports() -> None:
    """domain/evaluation.py must never import sqlalchemy, fastapi, or fdim.infra."""
    eval_file = Path(__file__).resolve().parents[1] / "src" / "fdim" / "domain" / "evaluation.py"
    tree = ast.parse(eval_file.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(("fdim.infra", "fdim.api", "sqlalchemy", "fastapi"))

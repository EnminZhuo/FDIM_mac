"""Offline evaluation metric calculator aligned with proposal.md §4.1 (zero infra imports)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from fdim.core.protocols import TraceRecorder
from fdim.core.schemas.api import EvaluationRecord
from fdim.core.schemas.facts import ClinicalFact


def compute_problem_coverage(
    identified_problem_ids: set[str],
    expected_problem_ids: set[str],
) -> float:
    """Compute critical problem coverage rate (identified valid / doctor-annotated required)."""
    if not expected_problem_ids:
        return 1.0
    return round(len(identified_problem_ids & expected_problem_ids) / len(expected_problem_ids), 4)


def compute_step_coverage(
    completed_valid_steps: set[str],
    expected_required_steps: set[str],
) -> float:
    """Compute critical analysis step coverage rate per proposal.md §4.1."""
    if not expected_required_steps:
        return 1.0
    return round(
        len(completed_valid_steps & expected_required_steps) / len(expected_required_steps),
        4,
    )


def compute_redundant_tool_call_rate(redundant_calls: int, total_calls: int) -> float:
    """Compute redundant/ineffective tool call rate."""
    if total_calls <= 0:
        return 0.0
    return round(redundant_calls / total_calls, 4)


def compute_fact_macro_f1_and_temporality_confusion(
    predicted: list[ClinicalFact],
    gold: list[ClinicalFact],
) -> dict[str, Any]:
    """Compute equal-weighted FactType Macro-F1, TP/FP/FN, and current/historical confusion rate."""
    all_types = sorted({f.fact_type for f in gold} | {f.fact_type for f in predicted})
    per_type_f1: dict[str, float] = {}
    total_tp = total_fp = total_fn = 0

    for ftype in all_types:
        pred_keys = {
            (f.name, f.assertion, f.temporality) for f in predicted if f.fact_type == ftype
        }
        gold_keys = {(f.name, f.assertion, f.temporality) for f in gold if f.fact_type == ftype}
        tp = len(pred_keys & gold_keys)
        fp = len(pred_keys - gold_keys)
        fn = len(gold_keys - pred_keys)
        total_tp += tp
        total_fp += fp
        total_fn += fn
        denom = 2 * tp + fp + fn
        per_type_f1[ftype] = round((2 * tp) / denom, 4) if denom > 0 else 1.0

    macro_f1 = round(sum(per_type_f1.values()) / len(per_type_f1), 4) if per_type_f1 else 1.0

    # Temporality confusion rate over facts matched by (fact_type, name, assertion)
    gold_by_concept = {(f.fact_type, f.name, f.assertion): f.temporality for f in gold}
    compared = 0
    confused = 0
    for f in predicted:
        key = (f.fact_type, f.name, f.assertion)
        if key in gold_by_concept:
            compared += 1
            if f.temporality != gold_by_concept[key]:
                confused += 1

    confusion_rate = round(confused / compared, 4) if compared > 0 else 0.0
    return {
        "macro_f1": macro_f1,
        "temporality_confusion_rate": confusion_rate,
        "tp": total_tp,
        "fp": total_fp,
        "fn": total_fn,
        "per_type_f1": per_type_f1,
    }


def compute_retrieval_hit_at_5_and_mrr(
    ranked_results: list[list[str]],
    relevant_sets: list[set[str]],
) -> dict[str, float]:
    """Compute Hit Rate@5 and MRR over retrieval evaluation queries."""
    if not ranked_results or len(ranked_results) != len(relevant_sets):
        return {"hit_rate_at_5": 0.0, "mrr": 0.0}

    hits = 0
    reciprocal_ranks: list[float] = []
    for ranked, relevant in zip(ranked_results, relevant_sets, strict=True):
        top5 = ranked[:5]
        if any(doc_id in relevant for doc_id in top5):
            hits += 1
        rr = 0.0
        for rank, doc_id in enumerate(ranked, start=1):
            if doc_id in relevant:
                rr = 1.0 / rank
                break
        reciprocal_ranks.append(rr)

    n = len(ranked_results)
    return {
        "hit_rate_at_5": round(hits / n, 4),
        "mrr": round(sum(reciprocal_ranks) / n, 4),
    }


class EvaluationService:
    """Computes evaluation metrics and persists EvaluationRecord via TraceRecorder protocol."""

    def __init__(self, recorder: TraceRecorder) -> None:
        self._recorder = recorder

    async def save_evaluation(
        self,
        *,
        dataset_name: str,
        eval_type: str,
        sample_details: list[dict[str, Any]],
        summary_metrics: dict[str, Any],
        run_id: str | None = None,
    ) -> EvaluationRecord:
        record = EvaluationRecord(
            eval_id=f"EVAL-{uuid.uuid4().hex[:12]}",
            dataset_name=dataset_name,
            run_id=run_id,
            eval_type=eval_type,  # type: ignore[arg-type]
            sample_details=sample_details,
            summary_metrics=summary_metrics,
            created_at=datetime.now(UTC),
        )
        await self._recorder.record_evaluation(record)
        return record

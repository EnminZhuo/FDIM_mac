"""T8 acceptance tests: M6 hybrid BM25+vector+RRF+rerank and 4-stage multi-hop RAG loop."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from fdim.core.protocols import LLMCallResult
from fdim.core.schemas.workflow import M6Input
from fdim.domain.m6_rag import (
    HybridMedicalRetriever,
    M6AgenticRAG,
    _M6EvaluateResponse,
    _M6GenerateResponse,
    _M6PlanResponse,
)
from fdim.infra.llm import DeterministicMockLLM
from fdim.infra.retrieval import (
    LocalHashEmbedder,
    LocalLexicalReranker,
    load_seed_guideline_chunks,
)


def _make_retriever() -> HybridMedicalRetriever:
    return HybridMedicalRetriever(
        chunks=load_seed_guideline_chunks(),
        embedder=LocalHashEmbedder(),
        reranker=LocalLexicalReranker(),
    )


async def test_m6_multi_hop_gap_rewrite_hits_rivaroxaban_pt_interference() -> None:
    """Round 1 hits drug label overview with gap -> Round 2 rewrites query and hits PT clause."""
    # Restrict top_k=1 so round 1 ("利伐沙班 适应症 用法用量") hits C01 first,
    # triggering round 2 gap rewrite ("利伐沙班 凝血检验 PT 延长 干扰 停药窗口") -> hits C02!
    rag = M6AgenticRAG(llm=DeterministicMockLLM(), retriever=_make_retriever())
    res = await rag.run(
        M6Input(
            task_id="TASK-M6-RIVA",
            clinical_question="患者长期口服利伐沙班且PT延长至16.8s，利伐沙班是否干扰PT检验及术前如何停药？",
            patient_context_summary="58岁女性，房颤口服利伐沙班15mg qd，PT=16.8s",
            top_k=1,
        )
    )

    out = res.output
    assert out.rounds_used == 2
    assert out.exit_reason == "sufficient"
    assert "EVD:RIVA-LABEL:C01" in out.evidence_ids
    assert "EVD:RIVA-LABEL:C02" in out.evidence_ids
    assert out.unresolved_gaps == []


async def test_m6_enforces_max_queries_per_round_and_max_rounds_exit() -> None:
    """M6 caps queries to <=2 per round and exits cleanly at max_rounds=3 with unresolved gaps."""

    class _AlwaysInsufficientLLM:
        def __init__(self) -> None:
            self.round_idx = 0

        async def complete_structured[T: BaseModel](
            self,
            *,
            node_name: str,
            messages: list[dict[str, str]],
            response_schema: type[T],
            timeout_seconds: float,
        ) -> LLMCallResult[T]:
            if node_name == "m6_plan":
                self.round_idx += 1
                # Intentionally emit 4 queries to verify hard cap at 2/round
                queries_by_round = {
                    1: ["实性肺结节 增大", "磨玻璃结节", "extra3", "extra4"],
                    2: ["胸腺瘤 重症肌无力", "前纵隔占位 活检", "extra3"],
                    3: ["食管占位 超声内镜", "青霉素 过敏 抗生素", "extra3"],
                }
                parsed: Any = _M6PlanResponse(queries=queries_by_round[self.round_idx])
            elif node_name == "m6_evaluate":
                parsed = _M6EvaluateResponse(
                    sufficient=False,
                    evidence_gaps=[f"round-{self.round_idx}-仍缺罕见突变循证依据"],
                )
            else:
                parsed = _M6GenerateResponse(
                    answer="已达最大轮次，汇总现有切片。",
                    applicability_notes="存在未解缺口。",
                )
            return LLMCallResult(
                parsed=parsed,
                provider="stub",
                model_name="stub-m6",
                latency_ms=1,
            )

    rag = M6AgenticRAG(llm=_AlwaysInsufficientLLM(), retriever=_make_retriever())
    res = await rag.run(
        M6Input(
            task_id="TASK-MAX-ROUNDS",
            clinical_question="罕见胸外科突变靶向方案",
            patient_context_summary="肺腺癌",
            max_rounds=3,
            max_queries_per_round=2,
            top_k=2,
        )
    )

    out = res.output
    assert out.rounds_used == 3
    assert len(out.queries_executed) == 6  # strictly <= 2 * 3
    assert out.exit_reason == "max_rounds"
    assert len(out.unresolved_gaps) == 1


async def test_m6_no_progress_exit_after_two_zero_new_chunk_rounds() -> None:
    """Two consecutive rounds adding 0 new chunks must exit cleanly with no_progress."""

    class _StuckLLM:
        async def complete_structured[T: BaseModel](
            self,
            *,
            node_name: str,
            messages: list[dict[str, str]],
            response_schema: type[T],
            timeout_seconds: float,
        ) -> LLMCallResult[T]:
            if node_name == "m6_plan":
                parsed: Any = _M6PlanResponse(queries=["利伐沙班 适应症"])
            elif node_name == "m6_evaluate":
                parsed = _M6EvaluateResponse(sufficient=False, evidence_gaps=["仍缺特定罕见条款"])
            else:
                parsed = _M6GenerateResponse(
                    answer="无进展退出摘要。",
                    applicability_notes="如实回传缺口。",
                )
            return LLMCallResult(parsed=parsed, provider="stub", model_name="stub-m6", latency_ms=1)

    rag = M6AgenticRAG(llm=_StuckLLM(), retriever=_make_retriever())
    res = await rag.run(
        M6Input(
            task_id="TASK-NO-PROG",
            clinical_question="罕见条款",
            patient_context_summary="房颤",
            max_rounds=3,
            top_k=2,
        )
    )
    assert res.output.exit_reason == "no_progress"
    assert res.output.rounds_used == 3
    assert res.output.unresolved_gaps == ["仍缺特定罕见条款"]


async def test_m6_budget_exhausted_exit() -> None:
    """When LLM call budget is reached, M6 exits cleanly with budget_exhausted."""
    rag = M6AgenticRAG(
        llm=DeterministicMockLLM(),
        retriever=_make_retriever(),
        max_llm_calls=2,  # allows only 1 plan + 1 evaluate before budget exhaustion
    )
    res = await rag.run(
        M6Input(
            task_id="TASK-BUDGET",
            clinical_question="患者长期口服利伐沙班且PT延长至16.8s，是否干扰PT？",
            patient_context_summary="利伐沙班 PT",
            top_k=1,
        )
    )
    assert res.output.exit_reason == "budget_exhausted"
    assert res.output.evidence_ids == [c.evidence_id for c in res.output.evidence_chunks]

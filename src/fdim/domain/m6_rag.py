"""M6 Agentic RAG sub-agent: hybrid BM25+vector+RRF+rerank in a 4-stage LangGraph sub-loop."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import Field
from rank_bm25 import BM25Okapi

from fdim.core.protocols import Embedder, LLMCallResult, LLMClient, Reranker
from fdim.core.schemas.his import StrictModel
from fdim.core.schemas.workflow import M6EvidenceChunk, M6ExitReason, M6Input, M6Output

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]")


def _tokenize(text: str) -> list[str]:
    units = _TOKEN_RE.findall(text.lower())
    tokens = list(units)
    for i in range(len(units) - 1):
        if len(units[i]) == 1 and len(units[i + 1]) == 1:
            tokens.append(units[i] + units[i + 1])
    return tokens


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=False))


class _M6PlanResponse(StrictModel):
    queries: list[str] = Field(default_factory=list)


class _M6EvaluateResponse(StrictModel):
    sufficient: bool
    evidence_gaps: list[str] = Field(default_factory=list)


class _M6GenerateResponse(StrictModel):
    answer: str
    applicability_notes: str


class _M6GraphState(TypedDict):
    task_id: str
    clinical_question: str
    patient_context_summary: str
    department: str
    max_rounds: int
    max_queries_per_round: int
    top_k: int
    max_llm_calls: int
    rounds_used: int
    current_queries: list[str]
    queries_executed: list[str]
    collected_chunks: dict[str, M6EvidenceChunk]
    evidence_gaps: list[str]
    consecutive_no_progress: int
    exit_reason: M6ExitReason | None
    llm_calls: list[LLMCallResult[Any]]
    final_output: M6Output | None


@dataclass(slots=True)
class M6ExecutionResult:
    """Result returned by M6 sub-agent including per-call LLM telemetry."""

    output: M6Output
    llm_calls: list[LLMCallResult[Any]] = field(default_factory=list)


class HybridMedicalRetriever:
    """Dual-path BM25 + dense vector retrieval with RRF fusion and Reranker scoring."""

    def __init__(
        self,
        *,
        chunks: list[M6EvidenceChunk],
        embedder: Embedder,
        reranker: Reranker,
        bm25_top_k: int = 50,
        dense_top_k: int = 50,
        rrf_pool_size: int = 40,
        rrf_k: int = 60,
    ) -> None:
        self._chunks = list(chunks)
        self._embedder = embedder
        self._reranker = reranker
        self._bm25_top_k = bm25_top_k
        self._dense_top_k = dense_top_k
        self._rrf_pool_size = rrf_pool_size
        self._rrf_k = rrf_k

        self._doc_texts = [
            " ".join(
                [
                    c.doc_title,
                    c.section,
                    c.content,
                    " ".join(c.applicability_conditions),
                    " ".join(c.exceptions),
                ]
            )
            for c in self._chunks
        ]
        tokenized_docs = [_tokenize(t) for t in self._doc_texts]
        self._bm25 = BM25Okapi(tokenized_docs) if tokenized_docs else None
        self._doc_vectors = self._embedder.embed_texts(self._doc_texts) if self._doc_texts else []

    def retrieve(self, queries: list[str], *, top_k: int = 5) -> list[M6EvidenceChunk]:
        """Run BM25 + vector recall, RRF fusion, and Reranker scoring for one round."""
        if not self._chunks or not queries:
            return []

        rrf_scores: dict[int, float] = {}
        for query in queries:
            # Sparse path: BM25
            assert self._bm25 is not None
            bm25_raw = list(self._bm25.get_scores(_tokenize(query)))
            bm25_ranked = sorted(
                range(len(self._chunks)),
                key=lambda i: (-bm25_raw[i], i),
            )[: self._bm25_top_k]

            # Dense path: cosine similarity over Embedder vectors
            q_vec = self._embedder.embed_texts([query])[0]
            dense_raw = [_cosine_similarity(q_vec, dv) for dv in self._doc_vectors]
            dense_ranked = sorted(
                range(len(self._chunks)),
                key=lambda i: (-dense_raw[i], i),
            )[: self._dense_top_k]

            for rank, idx in enumerate(bm25_ranked, start=1):
                rrf_scores[idx] = rrf_scores.get(idx, 0.0) + 1.0 / (self._rrf_k + rank)
            for rank, idx in enumerate(dense_ranked, start=1):
                rrf_scores[idx] = rrf_scores.get(idx, 0.0) + 1.0 / (self._rrf_k + rank)

        pool_indices = sorted(
            rrf_scores.keys(),
            key=lambda idx: (-rrf_scores[idx], idx),
        )[: self._rrf_pool_size]

        pool_docs = [self._doc_texts[idx] for idx in pool_indices]
        combined_query = " ".join(queries)
        reranked = self._reranker.rerank(combined_query, pool_docs, top_k=top_k)

        results: list[M6EvidenceChunk] = []
        for local_idx, score in reranked:
            chunk = self._chunks[pool_indices[local_idx]]
            results.append(chunk.model_copy(update={"score": score}))
        return results


class M6AgenticRAG:
    """LangGraph 4-stage sub-agent: Plan -> Retrieve -> Evaluate -> Generate."""

    def __init__(
        self,
        *,
        llm: LLMClient,
        retriever: HybridMedicalRetriever,
        timeout_seconds: float = 45.0,
        max_llm_calls: int = 12,
    ) -> None:
        self._llm = llm
        self._retriever = retriever
        self._timeout_seconds = timeout_seconds
        self._max_llm_calls = max_llm_calls
        self._graph = self._build_graph()

    def _build_graph(self) -> Any:
        builder: StateGraph[_M6GraphState] = StateGraph(_M6GraphState)
        builder.add_node("plan", self._plan_node)
        builder.add_node("retrieve", self._retrieve_node)
        builder.add_node("evaluate", self._evaluate_node)
        builder.add_node("generate", self._generate_node)

        builder.add_edge(START, "plan")
        builder.add_edge("plan", "retrieve")
        builder.add_edge("retrieve", "evaluate")
        builder.add_conditional_edges(
            "evaluate",
            self._route_after_evaluate,
            {"continue": "plan", "generate": "generate"},
        )
        builder.add_edge("generate", END)
        return builder.compile()

    async def run(self, request: M6Input) -> M6ExecutionResult:
        """Execute M6 four-stage retrieval sub-loop under strict round/query/progress guards."""
        init_state: _M6GraphState = {
            "task_id": request.task_id,
            "clinical_question": request.clinical_question,
            "patient_context_summary": request.patient_context_summary,
            "department": request.department,
            "max_rounds": request.max_rounds,
            "max_queries_per_round": request.max_queries_per_round,
            "top_k": request.top_k,
            "max_llm_calls": self._max_llm_calls,
            "rounds_used": 0,
            "current_queries": [],
            "queries_executed": [],
            "collected_chunks": {},
            "evidence_gaps": [],
            "consecutive_no_progress": 0,
            "exit_reason": None,
            "llm_calls": [],
            "final_output": None,
        }
        end_state: _M6GraphState = await self._graph.ainvoke(init_state)
        assert end_state["final_output"] is not None
        return M6ExecutionResult(
            output=end_state["final_output"],
            llm_calls=end_state["llm_calls"],
        )

    async def _plan_node(self, state: _M6GraphState) -> dict[str, Any]:
        next_round = state["rounds_used"] + 1
        llm_calls = list(state["llm_calls"])

        if len(llm_calls) >= state["max_llm_calls"]:
            return {
                "rounds_used": next_round,
                "current_queries": [],
                "exit_reason": "budget_exhausted",
            }

        gaps_text = "；".join(state["evidence_gaps"]) if state["evidence_gaps"] else "无（首轮）"
        messages = [
            {
                "role": "system",
                "content": (
                    "你是M6医学检索规划器。每轮最多生成2条精准检索查询，后续轮次仅围绕缺口改写。"
                ),
            },
            {
                "role": "user",
                "content": (
                    f"round={next_round}\n"
                    f"clinical_question={state['clinical_question']}\n"
                    f"patient_context={state['patient_context_summary']}\n"
                    f"evidence_gaps={gaps_text}"
                ),
            },
        ]
        res = await self._llm.complete_structured(
            node_name="m6_plan",
            messages=messages,
            response_schema=_M6PlanResponse,
            timeout_seconds=self._timeout_seconds,
        )
        llm_calls.append(res)
        # Hard cap: at most max_queries_per_round (2) queries per round
        capped = [q.strip() for q in res.parsed.queries if q.strip()][
            : state["max_queries_per_round"]
        ]
        return {
            "rounds_used": next_round,
            "current_queries": capped,
            "queries_executed": state["queries_executed"] + capped,
            "llm_calls": llm_calls,
        }

    async def _retrieve_node(self, state: _M6GraphState) -> dict[str, Any]:
        if state["exit_reason"] == "budget_exhausted":
            return {}

        hits = self._retriever.retrieve(state["current_queries"], top_k=state["top_k"])
        collected = dict(state["collected_chunks"])
        new_added = 0
        for chunk in hits:
            if chunk.evidence_id not in collected:
                collected[chunk.evidence_id] = chunk
                new_added += 1
            elif chunk.score > collected[chunk.evidence_id].score:
                collected[chunk.evidence_id] = chunk

        no_progress = 0 if new_added > 0 else state["consecutive_no_progress"] + 1
        return {
            "collected_chunks": collected,
            "consecutive_no_progress": no_progress,
        }

    async def _evaluate_node(self, state: _M6GraphState) -> dict[str, Any]:
        if state["exit_reason"] == "budget_exhausted":
            return {}

        llm_calls = list(state["llm_calls"])
        if len(llm_calls) >= state["max_llm_calls"]:
            return {"exit_reason": "budget_exhausted"}

        chunk_summary = "\n".join(
            f"{c.evidence_id} [{c.section}]: {c.content}"
            for c in state["collected_chunks"].values()
        )
        messages = [
            {
                "role": "system",
                "content": "你是M6证据充分性评估器。核对已命中切片是否完整回答问题与适用/例外。",
            },
            {
                "role": "user",
                "content": (
                    f"round={state['rounds_used']}\n"
                    f"clinical_question={state['clinical_question']}\n"
                    f"patient_context={state['patient_context_summary']}\n"
                    f"collected_evidence:\n{chunk_summary}"
                ),
            },
        ]
        res = await self._llm.complete_structured(
            node_name="m6_evaluate",
            messages=messages,
            response_schema=_M6EvaluateResponse,
            timeout_seconds=self._timeout_seconds,
        )
        llm_calls.append(res)

        exit_reason: M6ExitReason | None = None
        if res.parsed.sufficient:
            exit_reason = "sufficient"
        elif state["consecutive_no_progress"] >= 2:
            exit_reason = "no_progress"
        elif state["rounds_used"] >= state["max_rounds"]:
            exit_reason = "max_rounds"
        elif len(llm_calls) >= state["max_llm_calls"]:
            exit_reason = "budget_exhausted"

        return {
            "evidence_gaps": list(res.parsed.evidence_gaps),
            "exit_reason": exit_reason,
            "llm_calls": llm_calls,
        }

    @staticmethod
    def _route_after_evaluate(state: _M6GraphState) -> str:
        return "generate" if state["exit_reason"] is not None else "continue"

    async def _generate_node(self, state: _M6GraphState) -> dict[str, Any]:
        chunks = sorted(
            state["collected_chunks"].values(),
            key=lambda c: (-c.score, c.evidence_id),
        )
        evidence_ids = [c.evidence_id for c in chunks]
        exit_reason: M6ExitReason = state["exit_reason"] or "sufficient"
        llm_calls = list(state["llm_calls"])

        if len(llm_calls) < state["max_llm_calls"]:
            chunk_text = "\n".join(
                f"{c.evidence_id} ({c.doc_title}/{c.section}): {c.content} "
                f"适用={c.applicability_conditions} 例外={c.exceptions}"
                for c in chunks
            )
            messages = [
                {
                    "role": "system",
                    "content": "你是M6知识综合器。仅依据已命中的切片生成带适用条件的回答。",
                },
                {
                    "role": "user",
                    "content": (
                        f"clinical_question={state['clinical_question']}\n"
                        f"evidence:\n{chunk_text}\n"
                        f"unresolved_gaps={state['evidence_gaps']}"
                    ),
                },
            ]
            res = await self._llm.complete_structured(
                node_name="m6_generate",
                messages=messages,
                response_schema=_M6GenerateResponse,
                timeout_seconds=self._timeout_seconds,
            )
            llm_calls.append(res)
            answer = res.parsed.answer
            applicability_notes = res.parsed.applicability_notes
        else:
            answer = "已达检索调用预算上限，基于当前已命中切片返回阶段性证据摘要。"
            applicability_notes = "因预算限制提前退出，请结合未解缺口人工复核指南适用条件。"

        output = M6Output(
            task_id=state["task_id"],
            queries_executed=state["queries_executed"],
            rounds_used=max(1, state["rounds_used"]),
            exit_reason=exit_reason,
            answer=answer,
            evidence_chunks=chunks,
            evidence_ids=evidence_ids,
            applicability_notes=applicability_notes,
            unresolved_gaps=[] if exit_reason == "sufficient" else list(state["evidence_gaps"]),
        )
        return {"final_output": output, "llm_calls": llm_calls}

"""T7 acceptance tests: Mock/OpenAI-compatible LLM adapters, wall-clock timeout, seed guidelines."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from pydantic import BaseModel

from fdim.core.errors import FDIMError, InternalErrorCode
from fdim.core.schemas.workflow import PlanOutput
from fdim.infra.llm import DeterministicMockLLM, OpenAICompatibleHTTPAdapter
from fdim.infra.retrieval import (
    LocalHashEmbedder,
    LocalLexicalReranker,
    load_seed_guideline_chunks,
)


class _SimpleSchema(BaseModel):
    answer: str


async def test_openai_compatible_adapter_enforces_wall_clock_timeout() -> None:
    """Simulated slow/keep-alive hang must be interrupted by wall-clock MODEL_TIMEOUT."""

    async def hanging_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.5)
        return httpx.Response(200, json={})

    attempts: list[dict[str, object]] = []
    adapter = OpenAICompatibleHTTPAdapter(
        base_url="http://mock-llm.local/v1",
        model_name="deepseek-reasoner",
        max_transport_retries=1,
        retry_backoff_seconds=0.0,
        transport=httpx.MockTransport(hanging_handler),
        on_attempt=attempts.append,
    )

    with pytest.raises(FDIMError) as exc_info:
        await adapter.complete_structured(
            node_name="per_plan",
            messages=[{"role": "user", "content": "plan"}],
            response_schema=_SimpleSchema,
            timeout_seconds=0.05,
        )

    assert exc_info.value.code == InternalErrorCode.MODEL_TIMEOUT
    # Initial call + 1 retry = 2 independent attempt records
    assert len(attempts) == 2
    assert all(a["status"] == "timeout" for a in attempts)


async def test_openai_compatible_adapter_retries_503_and_keeps_missing_usage_null() -> None:
    """Transient 503 retries and recovers; missing upstream usage stays None (never 0)."""
    call_count = 0

    async def flaky_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return httpx.Response(503, json={"error": "overloaded"})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps({"answer": "ok"})}}],
                # Intentionally omit "usage" to test strict None accounting
            },
        )

    attempts: list[dict[str, object]] = []
    adapter = OpenAICompatibleHTTPAdapter(
        base_url="http://mock-llm.local/v1",
        model_name="qwen35-9b",
        max_transport_retries=2,
        retry_backoff_seconds=0.0,
        transport=httpx.MockTransport(flaky_handler),
        on_attempt=attempts.append,
    )

    res = await adapter.complete_structured(
        node_name="m3_analyze",
        messages=[{"role": "user", "content": "analyze"}],
        response_schema=_SimpleSchema,
        timeout_seconds=5.0,
    )

    assert res.parsed.answer == "ok"
    assert res.attempt_no == 2
    assert res.prompt_tokens is None
    assert res.completion_tokens is None
    assert res.total_tokens is None
    assert len(attempts) == 2
    assert attempts[0]["status"] == "failed"
    assert attempts[1]["status"] == "succeeded"


async def test_deterministic_mock_llm_supports_dual_lesion_plan_and_fault_injection() -> None:
    """DeterministicMockLLM generates dual-lesion DAG and allows scripted fault overrides."""
    mock = DeterministicMockLLM(omit_usage_nodes={"per_plan"})
    res = await mock.complete_structured(
        node_name="per_plan",
        messages=[{"role": "user", "content": "FACT-0001 病灶A 肺腺癌 病灶B 前上纵隔"}],
        response_schema=PlanOutput,
        timeout_seconds=10.0,
    )
    assert len(res.parsed.tasks) == 4
    task_04 = next(t for t in res.parsed.tasks if t.task_id == "TASK-04")
    assert set(task_04.depends_on) == {"TASK-01", "TASK-02", "TASK-03"}
    assert res.total_tokens is None

    mock.inject_response("m3_analyze", FDIMError(InternalErrorCode.MODEL_TIMEOUT, "injected"))
    with pytest.raises(FDIMError) as exc_info:
        await mock.complete_structured(
            node_name="m3_analyze",
            messages=[{"role": "user", "content": "test"}],
            response_schema=_SimpleSchema,
            timeout_seconds=1.0,
        )
    assert exc_info.value.code == InternalErrorCode.MODEL_TIMEOUT


def test_seed_guidelines_embedder_and_reranker() -> None:
    """Seed thoracic guideline corpus loads cleanly and retrieval adapters score relevant chunks."""
    chunks = load_seed_guideline_chunks()
    assert len(chunks) >= 16
    assert all(c.evidence_id.startswith("EVD:") for c in chunks)

    embedder = LocalHashEmbedder()
    vecs = embedder.embed_texts([c.content for c in chunks])
    assert len(vecs) == len(chunks)
    assert len(vecs[0]) == 128

    reranker = LocalLexicalReranker()
    ranked = reranker.rerank(
        query="利伐沙班 凝血检验 PT 延长 干扰 停药",
        documents=[f"{c.section} {c.content}" for c in chunks],
        top_k=3,
    )
    top_chunk = chunks[ranked[0][0]]
    assert top_chunk.evidence_id == "EVD:RIVA-LABEL:C02"

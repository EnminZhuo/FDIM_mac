"""Cross-layer abstract ports (Protocols) enforcing Clean Architecture boundaries."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from fdim.core.schemas.api import AuthContext, EvaluationRecord, RunStatus
from fdim.core.schemas.his import HISCategory


class LLMCallResult[T: BaseModel](BaseModel):
    """Structured LLM invocation result; missing upstream token counts stay None (never 0)."""

    model_config = ConfigDict(extra="forbid")

    parsed: T
    provider: str
    model_name: str
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    latency_ms: int = Field(ge=0)
    attempt_no: int = Field(default=1, ge=1)


@runtime_checkable
class LLMClient(Protocol):
    """Port for structured LLM completions (Mock or OpenAI-compatible HTTP)."""

    async def complete_structured[T: BaseModel](
        self,
        *,
        node_name: str,
        messages: list[dict[str, str]],
        response_schema: type[T],
        timeout_seconds: float,
    ) -> LLMCallResult[T]: ...


@runtime_checkable
class Embedder(Protocol):
    """Port for text embedding vectors used by M6 dense retrieval."""

    def embed_texts(self, texts: list[str]) -> list[list[float]]: ...


@runtime_checkable
class Reranker(Protocol):
    """Port for reranking candidate guideline chunks."""

    def rerank(
        self,
        query: str,
        documents: list[str],
        top_k: int,
    ) -> list[tuple[int, float]]: ...


@runtime_checkable
class HISUpstreamClient(Protocol):
    """Port for calling the upstream data team's 5 read-only HIS endpoints."""

    async def fetch_category(
        self,
        *,
        category: HISCategory,
        patient_id: str,
        encounter_id: str,
        auth: AuthContext,
    ) -> tuple[int, dict[str, Any]]: ...


@runtime_checkable
class TraceRecorder(Protocol):
    """Port for 4-table audit recording so domain/ never imports SQLAlchemy directly."""

    async def record_run_start(
        self,
        *,
        run_id: str,
        patient_id: str,
        encounter_id: str,
        actor_id: str,
        department: str,
    ) -> None: ...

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
    ) -> None: ...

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
    ) -> None: ...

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
    ) -> None: ...

    async def record_evaluation(self, record: EvaluationRecord) -> None: ...

"""M3 diagnostic analysis module with task-scoped reference hard validation & 1x repair."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from fdim.core.errors import FDIMError, InternalErrorCode
from fdim.core.protocols import LLMCallResult, LLMClient
from fdim.core.schemas.workflow import (
    HarnessContextPacket,
    M3Input,
    M3Output,
    M6Output,
)
from fdim.domain.harness import ContextHarness


def collect_visible_refs(m3_input: M3Input) -> set[str]:
    """Build exact set of source_ids and upstream evidence_ids visible to this M3 task."""
    visible: set[str] = {fact.source_id for fact in m3_input.facts}
    for up in m3_input.upstream_outputs:
        if isinstance(up, M6Output):
            visible.update(up.evidence_ids)
        elif isinstance(up, M3Output):
            visible.update(up.supporting_refs)
            visible.update(up.contradicting_refs)
    return visible


@dataclass(slots=True)
class M3ExecutionResult:
    """Output of M3 task execution with audit metadata."""

    output: M3Output
    context_packet: HarnessContextPacket
    llm_calls: list[LLMCallResult[Any]] = field(default_factory=list)
    validation_results: dict[str, Any] = field(default_factory=dict)


class M3DiagnosticAnalyzer:
    """Executes one isolated clinical analysis task and enforces visible-ref validation."""

    def __init__(
        self,
        *,
        llm: LLMClient,
        harness: ContextHarness,
        timeout_seconds: float = 60.0,
        max_repair_attempts: int = 1,
    ) -> None:
        self._llm = llm
        self._harness = harness
        self._timeout_seconds = timeout_seconds
        self._max_repair_attempts = max_repair_attempts

    async def analyze(
        self,
        m3_input: M3Input,
        *,
        department: str = "thoracic_surgery",
    ) -> M3ExecutionResult:
        """Run M3 analysis and reject out-of-scope references with at most 1 repair."""
        visible_refs = collect_visible_refs(m3_input)
        upstream_map = {up.task_id: up for up in m3_input.upstream_outputs}
        card_ids = [card.card_id for card in m3_input.problem_cards]

        problem_payload = (
            f"task_id={m3_input.task_id}\n"
            f"problem_id={m3_input.problem.problem_id}\n"
            f"problem_title={m3_input.problem.title}\n"
            f"problem_description={m3_input.problem.description}\n"
            f"visible_refs={sorted(visible_refs)}"
        )
        schema_text = json.dumps(M3Output.model_json_schema(), ensure_ascii=False)
        packet, messages = self._harness.assemble(
            node_name="m3_analyze",
            department=department,
            problem_payload=problem_payload,
            output_schema_text=schema_text,
            facts=m3_input.facts,
            fact_ids=[f.fact_id for f in m3_input.facts],
            upstream_outputs=upstream_map,
            upstream_task_ids=list(upstream_map.keys()),
            category_statuses=m3_input.category_statuses,
            problem_card_ids=card_ids or None,
        )

        llm_calls: list[LLMCallResult[Any]] = []
        res = await self._llm.complete_structured(
            node_name="m3_analyze",
            messages=messages,
            response_schema=M3Output,
            timeout_seconds=self._timeout_seconds,
        )
        llm_calls.append(res)
        output = res.parsed

        invalid_refs = self._find_invalid_refs(output, visible_refs)
        repaired = False

        if invalid_refs and self._max_repair_attempts > 0:
            repair_messages = [
                *messages,
                {
                    "role": "user",
                    "content": (
                        f"错误码 {InternalErrorCode.M3_INVALID_REFERENCE.value}："
                        f"以下引用不在本任务可见集合内：{invalid_refs}。"
                        f"仅允许引用 {sorted(visible_refs)}，严禁引用问题卡ID。请修复输出。"
                    ),
                },
            ]
            repair_res = await self._llm.complete_structured(
                node_name="m3_analyze_repair",
                messages=repair_messages,
                response_schema=M3Output,
                timeout_seconds=self._timeout_seconds,
            )
            llm_calls.append(repair_res)
            output = repair_res.parsed
            invalid_refs = self._find_invalid_refs(output, visible_refs)
            repaired = not invalid_refs

        if invalid_refs:
            raise FDIMError(
                InternalErrorCode.M3_INVALID_REFERENCE,
                f"M3 task '{m3_input.task_id}' emitted invalid references: {invalid_refs}",
                details={
                    "task_id": m3_input.task_id,
                    "invalid_refs": invalid_refs,
                    "visible_refs": sorted(visible_refs),
                },
            )

        return M3ExecutionResult(
            output=output,
            context_packet=packet,
            llm_calls=llm_calls,
            validation_results={
                "schema_valid": True,
                "refs_valid": True,
                "repaired": repaired,
            },
        )

    @staticmethod
    def _find_invalid_refs(output: M3Output, visible_refs: set[str]) -> list[str]:
        cited = list(output.supporting_refs) + list(output.contradicting_refs)
        return sorted({ref for ref in cited if ref not in visible_refs})

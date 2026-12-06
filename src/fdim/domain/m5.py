"""M5 diagnostic draft synthesis with global allowed_refs hard gate (contracts.md §4)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from fdim.core.errors import FDIMError, InternalErrorCode
from fdim.core.protocols import LLMCallResult, LLMClient
from fdim.core.schemas.facts import ClinicalFact
from fdim.core.schemas.his import DataStatus, HISCategory, SourceRecord
from fdim.core.schemas.workflow import (
    DiagnosticDraft,
    HarnessContextPacket,
    M3Output,
    M6EvidenceChunk,
    M6Output,
    M7Output,
    MissingInfoItem,
)
from fdim.domain.harness import ContextHarness


def build_allowed_refs(
    sources: list[SourceRecord],
    m6_evidences: list[M6EvidenceChunk],
) -> set[str]:
    """Construct backend-enforced allowed_refs; strictly excludes Skills/problem-card IDs."""
    return {s.source_id for s in sources} | {e.evidence_id for e in m6_evidences}


def validate_draft_references(
    draft: DiagnosticDraft,
    allowed_refs: set[str],
) -> tuple[list[str], list[str]]:
    """Return (invalid_refs_outside_allowed, body_refs_missing_from_sources)."""
    body_refs: set[str] = set()
    for p in draft.main_problems:
        body_refs.update(p.ref_ids)
    for d in draft.diagnostic_references:
        body_refs.update(d.ref_ids)
    for s in draft.supporting_evidence:
        body_refs.update(s.ref_ids)
    for c in draft.contradicting_evidence:
        body_refs.update(c.ref_ids)

    source_refs = {item.ref_id for item in draft.sources}
    all_cited = body_refs | source_refs

    invalid_refs = sorted(ref for ref in all_cited if ref not in allowed_refs)
    unlisted_body_refs = sorted(ref for ref in body_refs if ref not in source_refs)
    return invalid_refs, unlisted_body_refs


def _ensure_missing_status_coverage(
    draft: DiagnosticDraft,
    category_statuses: dict[HISCategory, DataStatus],
    unresolved_gaps: list[str],
) -> DiagnosticDraft:
    """Deterministically ensure absent/unknown HIS statuses and M6 gaps appear in draft."""
    existing_items = list(draft.missing_information)
    existing_reasons_and_text = [(m.reason, m.item + " " + m.details) for m in existing_items]

    for cat, st in sorted(category_statuses.items()):
        if st == "absent":
            already = any(r == "data_absent" and cat in txt for r, txt in existing_reasons_and_text)
            if not already:
                existing_items.append(
                    MissingInfoItem(
                        item=f"资料类别 {cat}",
                        reason="data_absent",
                        details=f"上游查询完成且确认无 {cat} 记录（absent）。",
                    )
                )
        elif st == "unknown":
            already = any(
                r == "data_unknown" and cat in txt for r, txt in existing_reasons_and_text
            )
            if not already:
                existing_items.append(
                    MissingInfoItem(
                        item=f"资料类别 {cat}",
                        reason="data_unknown",
                        details=(
                            f"上游查询 {cat} 失败或状态未知（unknown），"
                            "绝不可推断为未检查或无病史，请医生核实。"
                        ),
                    )
                )

    for gap in unresolved_gaps:
        already = any(r == "evidence_gap" and gap in txt for r, txt in existing_reasons_and_text)
        if not already:
            existing_items.append(
                MissingInfoItem(
                    item="医学证据未解缺口",
                    reason="evidence_gap",
                    details=gap,
                )
            )

    if len(existing_items) == len(draft.missing_information):
        return draft
    return draft.model_copy(update={"missing_information": existing_items})


@dataclass(slots=True)
class M5ExecutionResult:
    """Validated 7-section draft plus audit metadata for post-commit publication."""

    draft: DiagnosticDraft
    allowed_refs: list[str]
    context_packet: HarnessContextPacket
    llm_calls: list[LLMCallResult[Any]] = field(default_factory=list)
    validation_results: dict[str, Any] = field(default_factory=dict)


class M5DraftSynthesizer:
    """Synthesizes 7-section DiagnosticDraft and enforces global allowed_refs publish gate."""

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

    async def synthesize(
        self,
        *,
        patient_id: str,
        encounter_id: str,
        department: str,
        facts: list[ClinicalFact],
        sources: list[SourceRecord],
        task_outputs: dict[str, M3Output | M6Output | M7Output],
        m6_evidences: list[M6EvidenceChunk],
        category_statuses: dict[HISCategory, DataStatus],
        unresolved_gaps: list[str],
    ) -> M5ExecutionResult:
        """Generate 7-section draft; block publication if allowed_refs gate fails after 1 repair."""
        allowed_refs = build_allowed_refs(sources, m6_evidences)
        payload = (
            f"patient_id={patient_id}, encounter_id={encounter_id}\n"
            f"allowed_refs={sorted(allowed_refs)}\n"
            f"unresolved_gaps={unresolved_gaps}"
        )
        schema_text = json.dumps(DiagnosticDraft.model_json_schema(), ensure_ascii=False)
        packet, messages = self._harness.assemble(
            node_name="m5_synthesize",
            department=department,
            problem_payload=payload,
            output_schema_text=schema_text,
            facts=facts,
            fact_ids=[f.fact_id for f in facts],
            upstream_outputs=task_outputs,
            upstream_task_ids=list(task_outputs.keys()),
            category_statuses=category_statuses,
        )

        llm_calls: list[LLMCallResult[Any]] = []
        res = await self._llm.complete_structured(
            node_name="m5_synthesize",
            messages=messages,
            response_schema=DiagnosticDraft,
            timeout_seconds=self._timeout_seconds,
        )
        llm_calls.append(res)
        draft = res.parsed

        invalid_refs, unlisted_body = validate_draft_references(draft, allowed_refs)
        repaired = False

        if (invalid_refs or unlisted_body) and self._max_repair_attempts > 0:
            repair_messages = [
                *messages,
                {
                    "role": "user",
                    "content": (
                        f"错误码 {InternalErrorCode.M5_INVALID_SOURCE_REFERENCE.value}："
                        f"越界引用={invalid_refs}，正文未列于sources的引用={unlisted_body}。"
                        f"仅允许使用 allowed_refs={sorted(allowed_refs)}，"
                        "严禁把问题卡目录ID（如 THX-PC-001 / NCI-TET）当作来源引用。请修复。"
                    ),
                },
            ]
            repair_res = await self._llm.complete_structured(
                node_name="m5_synthesize_repair",
                messages=repair_messages,
                response_schema=DiagnosticDraft,
                timeout_seconds=self._timeout_seconds,
            )
            llm_calls.append(repair_res)
            draft = repair_res.parsed
            invalid_refs, unlisted_body = validate_draft_references(draft, allowed_refs)
            repaired = not (invalid_refs or unlisted_body)

        if invalid_refs or unlisted_body:
            raise FDIMError(
                InternalErrorCode.M5_INVALID_SOURCE_REFERENCE,
                (
                    f"Blocked draft publication: invalid_refs={invalid_refs}, "
                    f"unlisted_body_refs={unlisted_body}"
                ),
                details={
                    "invalid_refs": invalid_refs,
                    "unlisted_body_refs": unlisted_body,
                    "allowed_refs_count": len(allowed_refs),
                },
            )

        draft = _ensure_missing_status_coverage(draft, category_statuses, unresolved_gaps)
        return M5ExecutionResult(
            draft=draft,
            allowed_refs=sorted(allowed_refs),
            context_packet=packet,
            llm_calls=llm_calls,
            validation_results={
                "schema_valid": True,
                "allowed_refs_valid": True,
                "repaired": repaired,
                "invalid_refs": [],
            },
        )

"""Harness layer: ID-based context isolation, 120K-byte 5-section budget, tool whitelist."""

from __future__ import annotations

import json
from typing import Any

from fdim.core.errors import FDIMError, InternalErrorCode
from fdim.core.schemas.facts import ClinicalFact
from fdim.core.schemas.his import DataStatus, HISCategory
from fdim.core.schemas.workflow import HarnessContextPacket, TrimStep
from fdim.domain.skills import SkillsRegistry

ALLOWED_TOOLS: frozenset[str] = frozenset({"M3", "M6", "M7"})

_PROTECTED_MARKERS: tuple[str, ...] = (
    "negative",
    "无",
    "否认",
    "contradict",
    "矛盾",
    "event_time",
    "recorded_at",
    "historical",
    "current",
    "SRC:",
    "EVD:",
    "FACT-",
    "unit",
    "ng/mL",
    "mmHg",
    "mm",
    "s",
    "absent",
    "unknown",
)


def validate_tool_allowed(tool_type: str) -> None:
    """Enforce strict tool whitelist (M3 / M6 / M7 only; zero shell or HIS writeback)."""
    if tool_type not in ALLOWED_TOOLS:
        raise FDIMError(
            InternalErrorCode.TOOL_NOT_ALLOWED,
            f"Tool '{tool_type}' is not in whitelist {sorted(ALLOWED_TOOLS)}",
            details={"tool_type": tool_type, "allowed_tools": sorted(ALLOWED_TOOLS)},
        )


def isolate_facts(
    all_facts: list[ClinicalFact],
    fact_ids: list[str] | None,
) -> list[ClinicalFact]:
    """Select strictly the authorized subset of facts bound to a task."""
    if fact_ids is None:
        return list(all_facts)
    allowed = set(fact_ids)
    return [fact for fact in all_facts if fact.fact_id in allowed]


def isolate_upstream_outputs(
    all_outputs: dict[str, Any],
    upstream_task_ids: list[str] | None,
) -> dict[str, Any]:
    """Select strictly the declared upstream task outputs for a task."""
    if not upstream_task_ids:
        return {}
    return {tid: all_outputs[tid] for tid in upstream_task_ids if tid in all_outputs}


def _utf8_sections_bytes(sections: dict[str, str]) -> int:
    return sum(len(f"[{k}]\n{v}\n".encode()) for k, v in sections.items())


def _is_protected_line(line: str) -> bool:
    return any(marker in line for marker in _PROTECTED_MARKERS)


def _deduplicate_and_compact_text(text: str) -> str:
    """Remove duplicate boilerplate lines and non-core filler while preserving protected facts."""
    seen: set[str] = set()
    kept_protected: list[str] = []
    kept_other: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line in seen:
            continue
        seen.add(line)
        if line.startswith("[REDUNDANT]"):
            continue
        if _is_protected_line(line):
            kept_protected.append(line)
        else:
            kept_other.append(line)

    # Protected clinical lines always survive; keep concise unique non-core lines if any
    return "\n".join(kept_protected + kept_other[:10])


class ContextHarness:
    """Assembles isolated, budget-protected 5-section messages for every model call."""

    def __init__(
        self,
        *,
        skills: SkillsRegistry,
        max_context_bytes: int = 120_000,
    ) -> None:
        self._skills = skills
        self._max_context_bytes = max_context_bytes

    def assemble(
        self,
        *,
        node_name: str,
        department: str,
        problem_payload: str,
        output_schema_text: str,
        facts: list[ClinicalFact] | None = None,
        fact_ids: list[str] | None = None,
        upstream_outputs: dict[str, Any] | None = None,
        upstream_task_ids: list[str] | None = None,
        category_statuses: dict[HISCategory, DataStatus] | None = None,
        problem_card_ids: list[str] | None = None,
        use_catalog_only: bool = False,
        examples_text: str = "",
        extra_background_lines: list[str] | None = None,
    ) -> tuple[HarnessContextPacket, list[dict[str, str]]]:
        """Assemble fresh isolated messages under strict UTF-8 byte budget without silent drop."""
        instructions = "\n\n".join(
            [
                self._skills.load_global_instructions(),
                self._skills.load_node_instructions(node_name),
                self._skills.load_department_instructions(department),
            ]
        )

        # Progressive Skills disclosure: Plan sees catalog only; Execute sees exact card bodies
        if use_catalog_only:
            catalog = self._skills.get_problem_card_catalog(department)
            procedures = json.dumps(
                [item.model_dump() for item in catalog],
                ensure_ascii=False,
                indent=2,
            )
            skills_hash = self._skills.compute_version_hash(
                department=department, node_name=node_name, card_ids=None
            )
        elif problem_card_ids:
            cards = self._skills.load_problem_cards(department, problem_card_ids)
            procedures = "\n\n---\n\n".join(card.body_markdown for card in cards)
            skills_hash = self._skills.compute_version_hash(
                department=department, node_name=node_name, card_ids=problem_card_ids
            )
        else:
            procedures = ""
            skills_hash = self._skills.compute_version_hash(
                department=department, node_name=node_name, card_ids=None
            )

        # Isolate patient facts and upstream task outputs strictly by ID
        selected_facts = isolate_facts(facts or [], fact_ids)
        selected_upstream = isolate_upstream_outputs(upstream_outputs or {}, upstream_task_ids)

        patient_lines: list[str] = [problem_payload]
        if category_statuses:
            status_line = "资料状态: " + ", ".join(
                f"{cat}={st}" for cat, st in sorted(category_statuses.items())
            )
            patient_lines.append(status_line)
        for fact in selected_facts:
            val_part = f" value={fact.value}" if fact.value is not None else ""
            unit_part = f" unit={fact.unit}" if fact.unit is not None else ""
            ev_part = f" event_time={fact.event_time.isoformat()}" if fact.event_time else ""
            rec_part = f" recorded_at={fact.recorded_at.isoformat()}" if fact.recorded_at else ""
            patient_lines.append(
                f"{fact.fact_id} [{fact.fact_type}] name={fact.name}{val_part}{unit_part} "
                f"assertion={fact.assertion} temporality={fact.temporality}"
                f"{ev_part}{rec_part} source={fact.source_id} quote={fact.quote}"
            )
        if selected_upstream:
            for tid, out in selected_upstream.items():
                serialized = (
                    out.model_dump_json()
                    if hasattr(out, "model_dump_json")
                    else json.dumps(out, ensure_ascii=False)
                )
                patient_lines.append(f"UPSTREAM({tid}): {serialized}")
        if extra_background_lines:
            patient_lines.extend(extra_background_lines)

        sections: dict[str, str] = {
            "instructions": instructions,
            "problem_and_patient": "\n".join(patient_lines),
            "procedures": procedures,
            "output_schema": output_schema_text,
            "examples": examples_text,
        }

        original_bytes = _utf8_sections_bytes(sections)
        trimmed_steps: list[TrimStep] = []

        # Step 1: Drop optional few-shot examples first
        if _utf8_sections_bytes(sections) > self._max_context_bytes and sections["examples"]:
            sections["examples"] = ""
            trimmed_steps.append("drop_examples")

        # Step 2: Deduplicate & compact non-core redundancy while strictly preserving clinical core
        if _utf8_sections_bytes(sections) > self._max_context_bytes:
            sections["problem_and_patient"] = _deduplicate_and_compact_text(
                sections["problem_and_patient"]
            )
            if sections["procedures"]:
                sections["procedures"] = _deduplicate_and_compact_text(sections["procedures"])
            trimmed_steps.append("deduplicate_redundancy")

        final_bytes = _utf8_sections_bytes(sections)
        if final_bytes > self._max_context_bytes:
            raise FDIMError(
                InternalErrorCode.CONTEXT_BUDGET_EXCEEDED,
                (
                    f"Context size {final_bytes} bytes still exceeds budget "
                    f"{self._max_context_bytes} bytes after deterministic trimming"
                ),
                details={
                    "node_name": node_name,
                    "original_bytes": original_bytes,
                    "final_bytes": final_bytes,
                    "max_bytes": self._max_context_bytes,
                    "trimmed_steps": trimmed_steps,
                },
            )

        packet = HarnessContextPacket(
            sections=sections,
            max_bytes=self._max_context_bytes,
            original_bytes=original_bytes,
            final_bytes=final_bytes,
            trimmed_steps=trimmed_steps,
            skills_version_hash=skills_hash,
        )

        # Always reconstruct fresh, isolated messages per call
        user_body = "\n\n".join(
            f"## {name}\n{sections[name]}"
            for name in ("problem_and_patient", "procedures", "output_schema", "examples")
            if sections[name]
        )
        messages = [
            {"role": "system", "content": sections["instructions"]},
            {"role": "user", "content": user_body},
        ]
        return packet, messages

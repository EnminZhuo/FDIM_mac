"""LangGraph PER main orchestrator: Fetch+M1 -> Plan -> Execute -> Receive -> Replan -> M5."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from fdim.core.errors import FDIMError, InternalErrorCode
from fdim.core.protocols import LLMCallResult, LLMClient, TraceRecorder
from fdim.core.schemas.api import AuthContext, RunStatus, SSEEvent, SSEEventType
from fdim.core.schemas.facts import ClinicalFactBundle
from fdim.core.schemas.his import DataStatus, HISCategory, PatientDataBundle
from fdim.core.schemas.workflow import (
    DiagnosticDraft,
    M3Input,
    M3Output,
    M6EvidenceChunk,
    M6Input,
    M6Output,
    M7Input,
    M7Output,
    PlanOutput,
    PlanTask,
    ProblemItem,
    ReplanDecision,
)
from fdim.domain.harness import ContextHarness, validate_tool_allowed
from fdim.domain.his import HISAuthError, HISDataFetcher
from fdim.domain.m1 import M1FactExtractor
from fdim.domain.m3 import M3DiagnosticAnalyzer
from fdim.domain.m5 import M5DraftSynthesizer
from fdim.domain.m6_rag import M6AgenticRAG
from fdim.domain.m7_stub import M7ImagingStub
from fdim.domain.skills import SkillsRegistry

EventCallback = Callable[[SSEEvent], Awaitable[None] | None]


def validate_task_dag(tasks: list[PlanTask]) -> None:
    """Validate tool whitelist, dependency existence, and DAG acyclicity via Kahn's sort."""
    ids = [t.task_id for t in tasks]
    if len(ids) != len(set(ids)):
        raise FDIMError(
            InternalErrorCode.DEPENDENCY_CYCLE,
            "Duplicate task_id detected in plan DAG",
            details={"task_ids": ids},
        )
    id_set = set(ids)
    in_degree: dict[str, int] = {t.task_id: 0 for t in tasks}
    adj: dict[str, list[str]] = {t.task_id: [] for t in tasks}

    for task in tasks:
        validate_tool_allowed(task.tool_type)
        for dep in task.depends_on:
            if dep not in id_set:
                raise FDIMError(
                    InternalErrorCode.DEPENDENCY_CYCLE,
                    f"Task '{task.task_id}' depends on non-existent task '{dep}'",
                    details={"task_id": task.task_id, "missing_dependency": dep},
                )
            adj[dep].append(task.task_id)
            in_degree[task.task_id] += 1

    queue: deque[str] = deque(tid for tid, deg in in_degree.items() if deg == 0)
    visited = 0
    while queue:
        curr = queue.popleft()
        visited += 1
        for nxt in adj[curr]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if visited != len(tasks):
        cycle_nodes = [tid for tid, deg in in_degree.items() if deg > 0]
        raise FDIMError(
            InternalErrorCode.DEPENDENCY_CYCLE,
            f"Dependency cycle detected among tasks: {cycle_nodes}",
            details={"cycle_nodes": cycle_nodes},
        )


def select_next_ready_task(tasks: list[PlanTask]) -> PlanTask | None:
    """Deterministically select first pending task whose depends_on are all completed."""
    completed_ids = {t.task_id for t in tasks if t.status == "completed"}
    for task in tasks:
        if task.status == "pending" and all(dep in completed_ids for dep in task.depends_on):
            return task
    return None


def merge_replan_tasks(
    existing_tasks: list[PlanTask],
    updated_tasks: list[PlanTask] | None,
    drop_task_ids: list[str],
) -> list[PlanTask]:
    """Preserve all completed tasks verbatim while merging updated/new pending tasks."""
    completed = [t for t in existing_tasks if t.status == "completed"]
    completed_ids = {t.task_id for t in completed}
    drop_set = set(drop_task_ids)

    merged: list[PlanTask] = list(completed)
    if updated_tasks is not None:
        seen_ids = set(completed_ids)
        for candidate in updated_tasks:
            if candidate.task_id in seen_ids:
                continue
            if candidate.task_id in drop_set and not candidate.required:
                continue
            merged.append(candidate.model_copy(update={"status": "pending"}))
            seen_ids.add(candidate.task_id)
    else:
        for task in existing_tasks:
            if task.task_id in completed_ids:
                continue
            if task.task_id in drop_set and not task.required:
                merged.append(task.model_copy(update={"status": "skipped"}))
            else:
                merged.append(task)

    validate_task_dag(merged)
    return merged


class _WorkflowState(TypedDict):
    run_id: str
    patient_id: str
    encounter_id: str
    department: str
    auth: AuthContext
    data_bundle: PatientDataBundle | None
    fact_bundle: ClinicalFactBundle | None
    category_statuses: dict[HISCategory, DataStatus]
    problem_set: list[ProblemItem]
    plan_tasks: list[PlanTask]
    plan_revision: int
    current_task_id: str | None
    current_raw_output: M3Output | M6Output | M7Output | None
    current_step_meta: dict[str, Any]
    task_outputs: dict[str, M3Output | M6Output | M7Output]
    execution_order: list[str]
    m6_evidences: dict[str, M6EvidenceChunk]
    unresolved_gaps: list[str]
    iterations: int
    last_step_id: str | None
    replan_route: str
    draft: DiagnosticDraft | None
    status: RunStatus
    error_code: str | None
    error_message: str | None


@dataclass(slots=True)
class OrchestratorRunResult:
    """Summary returned after PER main graph terminates."""

    run_id: str
    status: RunStatus
    category_statuses: dict[HISCategory, DataStatus] = field(default_factory=dict)
    execution_order: list[str] = field(default_factory=list)
    plan_revision: int = 1
    draft: DiagnosticDraft | None = None
    error_code: str | None = None
    error_message: str | None = None


class PEROrchestrator:
    """Centralized LangGraph Plan-Execute-Replan orchestrator with 4-table audit recording."""

    def __init__(
        self,
        *,
        his_fetcher: HISDataFetcher,
        m1_extractor: M1FactExtractor,
        m3_analyzer: M3DiagnosticAnalyzer,
        m5_synthesizer: M5DraftSynthesizer,
        m6_rag: M6AgenticRAG,
        m7_stub: M7ImagingStub,
        harness: ContextHarness,
        skills: SkillsRegistry,
        llm: LLMClient,
        recorder: TraceRecorder,
        timeout_seconds: float = 60.0,
        max_iterations: int = 12,
        max_repair_attempts: int = 1,
    ) -> None:
        self._his_fetcher = his_fetcher
        self._m1 = m1_extractor
        self._m3 = m3_analyzer
        self._m5 = m5_synthesizer
        self._m6 = m6_rag
        self._m7 = m7_stub
        self._harness = harness
        self._skills = skills
        self._llm = llm
        self._recorder = recorder
        self._timeout_seconds = timeout_seconds
        self._max_iterations = max_iterations
        self._max_repair_attempts = max_repair_attempts
        self._event_cb: EventCallback | None = None
        self._graph = self._build_graph()

    def _build_graph(self) -> Any:
        builder: StateGraph[_WorkflowState] = StateGraph(_WorkflowState)
        builder.add_node("fetch_and_m1", self._fetch_and_m1_node)
        builder.add_node("plan", self._plan_node)
        builder.add_node("execute", self._execute_node)
        builder.add_node("receive", self._receive_node)
        builder.add_node("replan", self._replan_node)
        builder.add_node("m5_synthesize", self._m5_node)

        builder.add_edge(START, "fetch_and_m1")
        builder.add_conditional_edges(
            "fetch_and_m1",
            lambda s: "end" if s["status"] == "failed" else "plan",
            {"plan": "plan", "end": END},
        )
        builder.add_conditional_edges(
            "plan",
            lambda s: "end" if s["status"] == "failed" else "execute",
            {"execute": "execute", "end": END},
        )
        builder.add_conditional_edges(
            "execute",
            self._route_after_execute,
            {"receive": "receive", "m5": "m5_synthesize", "end": END},
        )
        builder.add_conditional_edges(
            "receive",
            lambda s: "end" if s["status"] == "failed" else "replan",
            {"replan": "replan", "end": END},
        )
        builder.add_conditional_edges(
            "replan",
            lambda s: s["replan_route"],
            {"execute": "execute", "m5": "m5_synthesize", "end": END},
        )
        builder.add_edge("m5_synthesize", END)
        return builder.compile()

    async def run(
        self,
        *,
        run_id: str,
        patient_id: str,
        encounter_id: str,
        auth: AuthContext,
        department: str = "thoracic_surgery",
        on_event: EventCallback | None = None,
    ) -> OrchestratorRunResult:
        """Execute full diagnostic workflow and persist all 4-table audit records."""
        self._event_cb = on_event
        await self._recorder.record_run_start(
            run_id=run_id,
            patient_id=patient_id,
            encounter_id=encounter_id,
            actor_id=auth.actor_id,
            department=department,
        )
        await self._recorder.record_run_update(run_id=run_id, status="running")

        init_state: _WorkflowState = {
            "run_id": run_id,
            "patient_id": patient_id,
            "encounter_id": encounter_id,
            "department": department,
            "auth": auth,
            "data_bundle": None,
            "fact_bundle": None,
            "category_statuses": {},
            "problem_set": [],
            "plan_tasks": [],
            "plan_revision": 1,
            "current_task_id": None,
            "current_raw_output": None,
            "current_step_meta": {},
            "task_outputs": {},
            "execution_order": [],
            "m6_evidences": {},
            "unresolved_gaps": [],
            "iterations": 0,
            "last_step_id": None,
            "replan_route": "execute",
            "draft": None,
            "status": "running",
            "error_code": None,
            "error_message": None,
        }

        try:
            end_state: _WorkflowState = await self._graph.ainvoke(init_state)
        except asyncio.CancelledError:
            await self._recorder.record_run_update(
                run_id=run_id,
                status="interrupted",
                error_code="RUN_INTERRUPTED",
                error_message="Run was interrupted before completion (audit retained; no resume).",
            )
            raise
        except (FDIMError, HISAuthError) as exc:
            code = exc.code.value if isinstance(exc, FDIMError) else exc.external_code.value
            await self._recorder.record_run_update(
                run_id=run_id,
                status="failed",
                error_code=code,
                error_message=exc.safe_message,
            )
            await self._emit(
                run_id, "run_failed", {"error_code": code, "message": exc.safe_message}
            )
            return OrchestratorRunResult(
                run_id=run_id,
                status="failed",
                error_code=code,
                error_message=exc.safe_message,
            )
        finally:
            self._event_cb = None

        return OrchestratorRunResult(
            run_id=run_id,
            status=end_state["status"],
            category_statuses=end_state["category_statuses"],
            execution_order=end_state["execution_order"],
            plan_revision=end_state["plan_revision"],
            draft=end_state["draft"],
            error_code=end_state["error_code"],
            error_message=end_state["error_message"],
        )

    async def _fetch_and_m1_node(self, state: _WorkflowState) -> dict[str, Any]:
        run_id = state["run_id"]
        his_step_id = self._new_step_id("his")
        started = time.perf_counter()

        try:
            data_bundle = await self._his_fetcher.fetch_patient_bundle(
                patient_id=state["patient_id"],
                encounter_id=state["encounter_id"],
                auth=state["auth"],
            )
        except (FDIMError, HISAuthError) as exc:
            code = exc.code.value if isinstance(exc, FDIMError) else exc.external_code.value
            return await self._fail_run(
                state=state,
                step_id=his_step_id,
                node_name="his_fetch",
                error_code=code,
                error_message=exc.safe_message,
                validation_results={"his_ok": False, "error_code": code},
            )

        category_statuses = {cat: res.data_status for cat, res in data_bundle.categories.items()}
        his_latency = int((time.perf_counter() - started) * 1000)
        await self._recorder.record_run_update(
            run_id=run_id,
            status="running",
            category_statuses=category_statuses,
            his_snapshot=data_bundle.model_dump(mode="json"),
        )
        await self._recorder.record_step(
            step_execution_id=his_step_id,
            run_id=run_id,
            node_name="his_fetch",
            status="completed",
            output_payload={
                "category_statuses": category_statuses,
                "sources": len(data_bundle.sources),
            },
            validation_results={"three_layer_checkpoint": True},
            latency_ms=his_latency,
        )
        await self._emit(
            run_id, "his_fetched", {"category_statuses": category_statuses}, his_step_id
        )

        # M1 dual-path extraction
        m1_step_id = self._new_step_id("m1")
        m1_started = time.perf_counter()
        try:
            m1_res = await self._m1.extract(data_bundle)
        except FDIMError as exc:
            return await self._fail_run(
                state=state,
                step_id=m1_step_id,
                node_name="m1_extract",
                error_code=exc.code.value,
                error_message=exc.safe_message,
                parent_step_id=his_step_id,
                validation_results={"m1_ok": False, "error_code": exc.code.value},
            )

        m1_latency = int((time.perf_counter() - m1_started) * 1000)
        await self._recorder.record_step(
            step_execution_id=m1_step_id,
            run_id=run_id,
            parent_step_id=his_step_id,
            node_name="m1_extract",
            status="completed",
            input_refs={"source_ids": [s.source_id for s in data_bundle.sources]},
            output_payload={
                "facts_count": len(m1_res.bundle.facts),
                "processing": m1_res.bundle.processing.model_dump(),
            },
            validation_results={"contiguous_quote_checked": True},
            latency_ms=m1_latency,
        )
        await self._record_llm_calls(run_id, m1_step_id, m1_res.llm_calls)
        await self._emit(
            run_id,
            "m1_completed",
            {"facts_count": len(m1_res.bundle.facts)},
            m1_step_id,
        )

        return {
            "data_bundle": data_bundle,
            "fact_bundle": m1_res.bundle,
            "category_statuses": category_statuses,
            "last_step_id": m1_step_id,
        }

    async def _plan_node(self, state: _WorkflowState) -> dict[str, Any]:
        run_id = state["run_id"]
        step_id = self._new_step_id("plan")
        started = time.perf_counter()
        fact_bundle = state["fact_bundle"]
        assert fact_bundle is not None

        profile_summary = fact_bundle.patient_profile.model_dump_json()
        schema_text = json.dumps(PlanOutput.model_json_schema(), ensure_ascii=False)
        try:
            packet, messages = self._harness.assemble(
                node_name="per_plan",
                department=state["department"],
                problem_payload=f"patient_profile={profile_summary}",
                output_schema_text=schema_text,
                facts=fact_bundle.facts,
                fact_ids=[f.fact_id for f in fact_bundle.facts],
                category_statuses=state["category_statuses"],
                use_catalog_only=True,
            )
            calls: list[LLMCallResult[Any]] = []
            res = await self._llm.complete_structured(
                node_name="per_plan",
                messages=messages,
                response_schema=PlanOutput,
                timeout_seconds=self._timeout_seconds,
            )
            calls.append(res)
            plan = res.parsed

            repaired = False
            try:
                validate_task_dag(plan.tasks)
            except FDIMError as dag_err:
                if (
                    dag_err.code == InternalErrorCode.DEPENDENCY_CYCLE
                    and self._max_repair_attempts > 0
                ):
                    repair_msgs = [
                        *messages,
                        {
                            "role": "user",
                            "content": (
                                f"错误码 {dag_err.code.value}：{dag_err.safe_message}。"
                                "请移除循环依赖或无效依赖后重新输出无环 PlanOutput。"
                            ),
                        },
                    ]
                    rep_res = await self._llm.complete_structured(
                        node_name="per_plan_repair",
                        messages=repair_msgs,
                        response_schema=PlanOutput,
                        timeout_seconds=self._timeout_seconds,
                    )
                    calls.append(rep_res)
                    plan = rep_res.parsed
                    validate_task_dag(plan.tasks)
                    repaired = True
                else:
                    raise
        except FDIMError as exc:
            return await self._fail_run(
                state=state,
                step_id=step_id,
                node_name="per_plan",
                error_code=exc.code.value,
                error_message=exc.safe_message,
                parent_step_id=state["last_step_id"],
                validation_results={"dag_acyclic": False, "error_code": exc.code.value},
            )

        latency_ms = int((time.perf_counter() - started) * 1000)
        await self._recorder.record_step(
            step_execution_id=step_id,
            run_id=run_id,
            parent_step_id=state["last_step_id"],
            node_name="per_plan",
            status="completed",
            plan_revision=plan.plan_revision,
            input_refs={"fact_ids": [f.fact_id for f in fact_bundle.facts]},
            output_payload=plan.model_dump(mode="json"),
            skills_version_hash=packet.skills_version_hash,
            model_version=calls[-1].model_name,
            validation_results={"dag_acyclic": True, "repaired": repaired},
            latency_ms=latency_ms,
        )
        await self._record_llm_calls(run_id, step_id, calls)
        await self._emit(
            run_id,
            "plan_created",
            {"plan_revision": plan.plan_revision, "task_count": len(plan.tasks)},
            step_id,
        )

        return {
            "problem_set": plan.problem_set,
            "plan_tasks": plan.tasks,
            "plan_revision": plan.plan_revision,
            "last_step_id": step_id,
        }

    async def _execute_node(self, state: _WorkflowState) -> dict[str, Any]:
        task = select_next_ready_task(state["plan_tasks"])
        if task is None:
            return {"current_task_id": None, "current_raw_output": None}

        run_id = state["run_id"]
        step_id = self._new_step_id(f"exec_{task.task_id}")
        started = time.perf_counter()
        fact_bundle = state["fact_bundle"]
        assert fact_bundle is not None

        await self._emit(
            run_id,
            "task_started",
            {"task_id": task.task_id, "tool_type": task.tool_type, "title": task.title},
            step_id,
        )

        try:
            validate_tool_allowed(task.tool_type)
            if task.tool_type == "M3":
                problem = next(
                    (p for p in state["problem_set"] if p.problem_id == task.problem_id),
                    ProblemItem(
                        problem_id=task.problem_id,
                        title=task.title,
                        description=task.title,
                    ),
                )
                task_facts = (
                    [f for f in fact_bundle.facts if f.fact_id in set(task.fact_ids)]
                    if task.fact_ids
                    else list(fact_bundle.facts)
                )
                upstream_list = [
                    state["task_outputs"][dep]
                    for dep in task.depends_on
                    if dep in state["task_outputs"]
                ]
                cards = (
                    self._skills.load_problem_cards(state["department"], task.problem_card_ids)
                    if task.problem_card_ids
                    else []
                )
                m3_res = await self._m3.analyze(
                    M3Input(
                        task_id=task.task_id,
                        problem=problem,
                        facts=task_facts,
                        upstream_outputs=upstream_list,
                        problem_cards=cards,
                        category_statuses=state["category_statuses"],
                    ),
                    department=state["department"],
                )
                return {
                    "current_task_id": task.task_id,
                    "current_raw_output": m3_res.output,
                    "current_step_meta": {
                        "step_id": step_id,
                        "node_name": "m3_analyze",
                        "skills_version_hash": m3_res.context_packet.skills_version_hash,
                        "llm_calls": m3_res.llm_calls,
                        "validation_results": m3_res.validation_results,
                        "input_refs": {
                            "fact_ids": [f.fact_id for f in task_facts],
                            "upstream_task_ids": list(task.depends_on),
                            "problem_card_ids": list(task.problem_card_ids),
                        },
                        "latency_ms": int((time.perf_counter() - started) * 1000),
                    },
                }

            if task.tool_type == "M6":
                summary_bits = [f"{f.name}:{f.value or f.assertion}" for f in fact_bundle.facts[:8]]
                m6_res = await self._m6.run(
                    M6Input(
                        task_id=task.task_id,
                        clinical_question=task.title,
                        patient_context_summary="；".join(summary_bits),
                        department=state["department"],
                    )
                )
                return {
                    "current_task_id": task.task_id,
                    "current_raw_output": m6_res.output,
                    "current_step_meta": {
                        "step_id": step_id,
                        "node_name": "m6_rag",
                        "skills_version_hash": self._skills.compute_version_hash(
                            department=state["department"], node_name="m6_rag"
                        ),
                        "llm_calls": m6_res.llm_calls,
                        "validation_results": {
                            "exit_reason": m6_res.output.exit_reason,
                            "rounds_used": m6_res.output.rounds_used,
                        },
                        "input_refs": {"question": task.title},
                        "latency_ms": int((time.perf_counter() - started) * 1000),
                    },
                }

            # M7 reserved stub
            m7_out = self._m7.run(
                M7Input(
                    task_id=task.task_id,
                    patient_id=state["patient_id"],
                    encounter_id=state["encounter_id"],
                    clinical_question=task.title,
                )
            )
            return {
                "current_task_id": task.task_id,
                "current_raw_output": m7_out,
                "current_step_meta": {
                    "step_id": step_id,
                    "node_name": "m7_stub",
                    "skills_version_hash": None,
                    "llm_calls": [],
                    "validation_results": {"stub": True},
                    "input_refs": {"task_id": task.task_id},
                    "latency_ms": int((time.perf_counter() - started) * 1000),
                },
            }
        except FDIMError as exc:
            return await self._fail_run(
                state=state,
                step_id=step_id,
                node_name=f"execute_{task.tool_type.lower()}",
                task_id=task.task_id,
                error_code=exc.code.value,
                error_message=exc.safe_message,
                parent_step_id=state["last_step_id"],
                validation_results={
                    "ok": False,
                    "error_code": exc.code.value,
                    "details": exc.details,
                },
            )

    @staticmethod
    def _route_after_execute(state: _WorkflowState) -> str:
        if state["status"] == "failed":
            return "end"
        if state["current_task_id"] is None:
            return "m5"
        return "receive"

    async def _receive_node(self, state: _WorkflowState) -> dict[str, Any]:
        task_id = state["current_task_id"]
        raw_out = state["current_raw_output"]
        meta = state["current_step_meta"]
        assert task_id is not None and raw_out is not None

        run_id = state["run_id"]
        step_id = meta["step_id"]

        updated_tasks = [
            t.model_copy(update={"status": "completed"}) if t.task_id == task_id else t
            for t in state["plan_tasks"]
        ]
        task_outputs = dict(state["task_outputs"])
        task_outputs[task_id] = raw_out

        m6_evidences = dict(state["m6_evidences"])
        unresolved_gaps = list(state["unresolved_gaps"])
        if isinstance(raw_out, M6Output):
            for chunk in raw_out.evidence_chunks:
                m6_evidences[chunk.evidence_id] = chunk
            for gap in raw_out.unresolved_gaps:
                if gap not in unresolved_gaps:
                    unresolved_gaps.append(gap)

        llm_calls: list[LLMCallResult[Any]] = meta.get("llm_calls", [])
        await self._recorder.record_step(
            step_execution_id=step_id,
            run_id=run_id,
            parent_step_id=state["last_step_id"],
            node_name=meta["node_name"],
            task_id=task_id,
            plan_revision=state["plan_revision"],
            input_refs=meta.get("input_refs", {}),
            output_payload=raw_out.model_dump(mode="json"),
            skills_version_hash=meta.get("skills_version_hash"),
            model_version=llm_calls[-1].model_name if llm_calls else None,
            validation_results=meta.get("validation_results", {}),
            status="completed",
            latency_ms=meta.get("latency_ms", 0),
        )
        await self._record_llm_calls(run_id, step_id, llm_calls)
        await self._emit(run_id, "task_completed", {"task_id": task_id}, step_id)

        return {
            "plan_tasks": updated_tasks,
            "task_outputs": task_outputs,
            "execution_order": [*state["execution_order"], task_id],
            "m6_evidences": m6_evidences,
            "unresolved_gaps": unresolved_gaps,
            "iterations": state["iterations"] + 1,
            "last_step_id": step_id,
            "current_task_id": None,
            "current_raw_output": None,
        }

    async def _replan_node(self, state: _WorkflowState) -> dict[str, Any]:
        run_id = state["run_id"]
        step_id = self._new_step_id("replan")
        started = time.perf_counter()

        pending_required = [t for t in state["plan_tasks"] if t.status == "pending" and t.required]
        pending_all = [t for t in state["plan_tasks"] if t.status == "pending"]
        completed_ids = [t.task_id for t in state["plan_tasks"] if t.status == "completed"]

        payload = (
            f"plan_revision={state['plan_revision']}\n"
            f"completed_task_ids={completed_ids}\n"
            f"pending_task_ids={[t.task_id for t in pending_all]}\n"
            f"pending_required_count={len(pending_required)}\n"
            f"iterations={state['iterations']}/{self._max_iterations}"
        )
        schema_text = json.dumps(ReplanDecision.model_json_schema(), ensure_ascii=False)
        try:
            packet, messages = self._harness.assemble(
                node_name="per_replan",
                department=state["department"],
                problem_payload=payload,
                output_schema_text=schema_text,
                upstream_outputs=state["task_outputs"],
                upstream_task_ids=completed_ids,
                category_statuses=state["category_statuses"],
            )
            res = await self._llm.complete_structured(
                node_name="per_replan",
                messages=messages,
                response_schema=ReplanDecision,
                timeout_seconds=self._timeout_seconds,
            )
            decision = res.parsed
        except FDIMError as exc:
            return await self._fail_run(
                state=state,
                step_id=step_id,
                node_name="per_replan",
                error_code=exc.code.value,
                error_message=exc.safe_message,
                parent_step_id=state["last_step_id"],
                validation_results={"replan_ok": False, "error_code": exc.code.value},
            )

        plan_tasks = list(state["plan_tasks"])
        plan_revision = state["plan_revision"]
        validation: dict[str, Any] = {"decision": decision.decision}
        route = "execute"

        if decision.decision == "update":
            try:
                plan_tasks = merge_replan_tasks(
                    plan_tasks,
                    decision.updated_tasks,
                    decision.drop_task_ids,
                )
                plan_revision += 1
                validation["dag_acyclic"] = True
            except FDIMError as exc:
                return await self._fail_run(
                    state=state,
                    step_id=step_id,
                    node_name="per_replan",
                    error_code=exc.code.value,
                    error_message=exc.safe_message,
                    parent_step_id=state["last_step_id"],
                    validation_results={"dag_acyclic": False, "error_code": exc.code.value},
                )
            route = "execute" if select_next_ready_task(plan_tasks) is not None else "m5"
        elif decision.decision == "synthesize":
            # Code hard gate: reject premature synthesize when required tasks remain pending!
            if pending_required and state["iterations"] < self._max_iterations:
                validation["synthesize_rejected"] = True
                validation["error_code"] = InternalErrorCode.REPLAN_SYNTHESIZE_REJECTED.value
                route = "execute"
            else:
                validation["synthesize_allowed"] = True
                route = "m5"
        else:
            if (
                select_next_ready_task(plan_tasks) is None
                or state["iterations"] >= self._max_iterations
            ):
                route = "m5"
            else:
                route = "execute"

        latency_ms = int((time.perf_counter() - started) * 1000)
        await self._recorder.record_step(
            step_execution_id=step_id,
            run_id=run_id,
            parent_step_id=state["last_step_id"],
            node_name="per_replan",
            plan_revision=plan_revision,
            input_refs={"completed_task_ids": completed_ids},
            output_payload=decision.model_dump(mode="json"),
            skills_version_hash=packet.skills_version_hash,
            model_version=res.model_name,
            validation_results=validation,
            status="completed",
            latency_ms=latency_ms,
        )
        await self._record_llm_calls(run_id, step_id, [res])
        await self._emit(
            run_id,
            "replan_decided",
            {"decision": decision.decision, "route": route, "plan_revision": plan_revision},
            step_id,
        )

        return {
            "plan_tasks": plan_tasks,
            "plan_revision": plan_revision,
            "replan_route": route,
            "last_step_id": step_id,
        }

    async def _m5_node(self, state: _WorkflowState) -> dict[str, Any]:
        run_id = state["run_id"]
        step_id = self._new_step_id("m5")
        started = time.perf_counter()
        fact_bundle = state["fact_bundle"]
        assert fact_bundle is not None

        try:
            m5_res = await self._m5.synthesize(
                patient_id=state["patient_id"],
                encounter_id=state["encounter_id"],
                department=state["department"],
                facts=fact_bundle.facts,
                sources=fact_bundle.sources,
                task_outputs=state["task_outputs"],
                m6_evidences=list(state["m6_evidences"].values()),
                category_statuses=state["category_statuses"],
                unresolved_gaps=state["unresolved_gaps"],
            )
        except FDIMError as exc:
            return await self._fail_run(
                state=state,
                step_id=step_id,
                node_name="m5_synthesize",
                task_id="M5",
                error_code=exc.code.value,
                error_message=exc.safe_message,
                parent_step_id=state["last_step_id"],
                validation_results={
                    "allowed_refs_valid": False,
                    "error_code": exc.code.value,
                    "details": exc.details,
                },
            )

        latency_ms = int((time.perf_counter() - started) * 1000)
        await self._recorder.record_step(
            step_execution_id=step_id,
            run_id=run_id,
            parent_step_id=state["last_step_id"],
            node_name="m5_synthesize",
            task_id="M5",
            plan_revision=state["plan_revision"],
            input_refs={"allowed_refs": m5_res.allowed_refs},
            output_payload=m5_res.draft.model_dump(mode="json"),
            skills_version_hash=m5_res.context_packet.skills_version_hash,
            model_version=m5_res.llm_calls[-1].model_name if m5_res.llm_calls else None,
            validation_results=m5_res.validation_results,
            status="completed",
            latency_ms=latency_ms,
        )
        await self._record_llm_calls(run_id, step_id, m5_res.llm_calls)

        # Publish gate: commit validated draft to DB FIRST, then emit draft_published readiness!
        await self._recorder.record_run_update(
            run_id=run_id,
            status="completed",
            draft=m5_res.draft.model_dump(mode="json"),
        )
        await self._emit(
            run_id,
            "draft_published",
            {
                "draft_ready": True,
                "detail_url": f"/api/v1/diagnostic-runs/{run_id}",
            },
            step_id,
        )
        return {
            "draft": m5_res.draft,
            "status": "completed",
            "last_step_id": step_id,
        }

    async def _fail_run(
        self,
        *,
        state: _WorkflowState,
        step_id: str,
        node_name: str,
        error_code: str,
        error_message: str,
        parent_step_id: str | None = None,
        task_id: str | None = None,
        validation_results: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        run_id = state["run_id"]
        await self._recorder.record_step(
            step_execution_id=step_id,
            run_id=run_id,
            parent_step_id=parent_step_id,
            node_name=node_name,
            task_id=task_id,
            plan_revision=state["plan_revision"],
            validation_results=validation_results or {"error_code": error_code},
            status="blocked",
            latency_ms=0,
        )
        await self._recorder.record_run_update(
            run_id=run_id,
            status="failed",
            draft=None,
            error_code=error_code,
            error_message=error_message,
        )
        await self._emit(
            run_id,
            "run_failed",
            {"error_code": error_code, "message": error_message},
            step_id,
        )
        return {
            "status": "failed",
            "draft": None,
            "error_code": error_code,
            "error_message": error_message,
            "replan_route": "end",
            "last_step_id": step_id,
        }

    async def _record_llm_calls(
        self,
        run_id: str,
        step_id: str,
        calls: list[LLMCallResult[Any]],
    ) -> None:
        for idx, call in enumerate(calls, start=1):
            await self._recorder.record_usage(
                usage_id=f"USG-{uuid.uuid4().hex[:12]}",
                run_id=run_id,
                step_execution_id=step_id,
                attempt_no=max(idx, call.attempt_no),
                provider=call.provider,
                model_name=call.model_name,
                prompt_tokens=call.prompt_tokens,
                completion_tokens=call.completion_tokens,
                total_tokens=call.total_tokens,
                latency_ms=call.latency_ms,
                billing_basis="token_usage" if call.total_tokens is not None else "unknown",
                status="succeeded",
            )

    async def _emit(
        self,
        run_id: str,
        event_type: SSEEventType,
        payload: dict[str, Any],
        step_id: str | None = None,
    ) -> None:
        if self._event_cb is None:
            return
        event = SSEEvent(
            run_id=run_id,
            event_type=event_type,
            timestamp=datetime.now(UTC),
            step_execution_id=step_id,
            payload=payload,
        )
        maybe_coro = self._event_cb(event)
        if asyncio.iscoroutine(maybe_coro):
            await maybe_coro

    @staticmethod
    def _new_step_id(prefix: str) -> str:
        return f"STEP-{prefix}-{uuid.uuid4().hex[:8]}"

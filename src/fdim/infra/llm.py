"""LLM adapters: DeterministicMockLLM and OpenAICompatibleHTTPAdapter with wall-clock timeout."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from fdim.core.errors import FDIMError, InternalErrorCode, redact_text
from fdim.core.protocols import LLMCallResult
from fdim.core.schemas.facts import CompactFactCandidate, CompactFactExtractionResponse
from fdim.core.schemas.workflow import (
    DiagnosticDraft,
    DiagnosticReferenceItem,
    DraftProblemItem,
    DraftSourceItem,
    EvidenceClaimItem,
    M3Output,
    M6Output,
    MissingInfoItem,
    PlanOutput,
    PlanTask,
    ProblemItem,
    ReplanDecision,
)

_SOURCE_ID_RE = re.compile(r"SRC:[a-z_]+:[A-Za-z0-9_-]+")
_EVIDENCE_ID_RE = re.compile(r"EVD:[A-Za-z0-9_-]+:[A-Za-z0-9_-]+")
_FACT_ID_RE = re.compile(r"FACT-\d{4}")


class OpenAICompatibleHTTPAdapter:
    """OpenAI-compatible HTTP LLM adapter with retries, wall-clock timeout, and strict Usage."""

    def __init__(
        self,
        *,
        base_url: str,
        model_name: str,
        api_key: str | None = None,
        provider: str = "openai_compatible",
        connect_timeout_seconds: float = 10.0,
        read_timeout_seconds: float = 30.0,
        max_transport_retries: int = 2,
        retry_backoff_seconds: float = 0.05,
        transport: httpx.AsyncBaseTransport | None = None,
        on_attempt: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model_name = model_name
        self._api_key = api_key
        self._provider = provider
        self._connect_timeout = connect_timeout_seconds
        self._read_timeout = read_timeout_seconds
        self._max_retries = max_transport_retries
        self._retry_backoff = retry_backoff_seconds
        self._transport = transport
        self._on_attempt = on_attempt

    async def complete_structured[T: BaseModel](
        self,
        *,
        node_name: str,
        messages: list[dict[str, str]],
        response_schema: type[T],
        timeout_seconds: float,
    ) -> LLMCallResult[T]:
        """Call /chat/completions under strict wall-clock timeout and parse into response_schema."""
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        payload: dict[str, Any] = {
            "model": self._model_name,
            "messages": messages,
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
        }

        total_attempts = self._max_retries + 1
        last_error: FDIMError | None = None

        timeout_cfg = httpx.Timeout(
            connect=self._connect_timeout,
            read=self._read_timeout,
            write=self._read_timeout,
            pool=self._connect_timeout,
        )

        async with httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout_cfg,
            transport=self._transport,
        ) as client:
            for attempt in range(1, total_attempts + 1):
                started = time.perf_counter()
                try:
                    # Enforce wall-clock timeout (protects against SSE keep-alive hang)
                    resp = await asyncio.wait_for(
                        client.post("/chat/completions", headers=headers, json=payload),
                        timeout=timeout_seconds,
                    )
                except (TimeoutError, httpx.TimeoutException) as exc:
                    latency_ms = int((time.perf_counter() - started) * 1000)
                    last_error = FDIMError(
                        InternalErrorCode.MODEL_TIMEOUT,
                        f"Wall-clock timeout ({timeout_seconds}s) in node '{node_name}': {exc}",
                        details={"node_name": node_name, "attempt_no": attempt},
                    )
                    self._emit_attempt(
                        node_name=node_name,
                        attempt_no=attempt,
                        latency_ms=latency_ms,
                        status="timeout",
                        error_code=InternalErrorCode.MODEL_TIMEOUT.value,
                    )
                    if attempt < total_attempts and self._retry_backoff > 0:
                        await asyncio.sleep(self._retry_backoff * attempt)
                    continue
                except httpx.HTTPError as exc:
                    latency_ms = int((time.perf_counter() - started) * 1000)
                    last_error = FDIMError(
                        InternalErrorCode.MODEL_TRANSPORT_ERROR,
                        f"HTTP transport error in node '{node_name}': {redact_text(str(exc))}",
                        details={"node_name": node_name, "attempt_no": attempt},
                    )
                    self._emit_attempt(
                        node_name=node_name,
                        attempt_no=attempt,
                        latency_ms=latency_ms,
                        status="failed",
                        error_code=InternalErrorCode.MODEL_TRANSPORT_ERROR.value,
                    )
                    if attempt < total_attempts and self._retry_backoff > 0:
                        await asyncio.sleep(self._retry_backoff * attempt)
                    continue

                latency_ms = int((time.perf_counter() - started) * 1000)
                if resp.status_code in {429, 500, 502, 503, 504}:
                    last_error = FDIMError(
                        InternalErrorCode.MODEL_TRANSPORT_ERROR,
                        f"Upstream LLM HTTP {resp.status_code} in node '{node_name}'",
                        details={
                            "node_name": node_name,
                            "attempt_no": attempt,
                            "http_status": resp.status_code,
                        },
                    )
                    self._emit_attempt(
                        node_name=node_name,
                        attempt_no=attempt,
                        latency_ms=latency_ms,
                        status="failed",
                        error_code=InternalErrorCode.MODEL_TRANSPORT_ERROR.value,
                    )
                    if attempt < total_attempts and self._retry_backoff > 0:
                        await asyncio.sleep(self._retry_backoff * attempt)
                    continue

                if resp.status_code != 200:
                    raise FDIMError(
                        InternalErrorCode.MODEL_TRANSPORT_ERROR,
                        f"Non-retryable LLM HTTP {resp.status_code} in node '{node_name}'",
                        details={"node_name": node_name, "http_status": resp.status_code},
                    )

                body = resp.json()
                usage = body.get("usage") or {}
                prompt_tokens = usage.get("prompt_tokens")
                completion_tokens = usage.get("completion_tokens")
                total_tokens = usage.get("total_tokens")

                try:
                    raw_content = body["choices"][0]["message"]["content"]
                    parsed_json = (
                        json.loads(raw_content) if isinstance(raw_content, str) else raw_content
                    )
                    parsed = response_schema.model_validate(parsed_json)
                except (
                    KeyError,
                    IndexError,
                    TypeError,
                    json.JSONDecodeError,
                    ValidationError,
                ) as e:
                    self._emit_attempt(
                        node_name=node_name,
                        attempt_no=attempt,
                        latency_ms=latency_ms,
                        status="schema_invalid",
                        error_code=InternalErrorCode.OUTPUT_SCHEMA_INVALID.value,
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        total_tokens=total_tokens,
                    )
                    raise FDIMError(
                        InternalErrorCode.OUTPUT_SCHEMA_INVALID,
                        f"Invalid structured output for '{node_name}': {e}",
                        details={"node_name": node_name},
                    ) from e

                self._emit_attempt(
                    node_name=node_name,
                    attempt_no=attempt,
                    latency_ms=latency_ms,
                    status="succeeded",
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                )
                return LLMCallResult(
                    parsed=parsed,
                    provider=self._provider,
                    model_name=self._model_name,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                    latency_ms=latency_ms,
                    attempt_no=attempt,
                )

        assert last_error is not None
        raise last_error

    def _emit_attempt(
        self,
        *,
        node_name: str,
        attempt_no: int,
        latency_ms: int,
        status: str,
        error_code: str | None = None,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        total_tokens: int | None = None,
    ) -> None:
        if self._on_attempt is not None:
            self._on_attempt(
                {
                    "node_name": node_name,
                    "attempt_no": attempt_no,
                    "provider": self._provider,
                    "model_name": self._model_name,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": total_tokens,
                    "latency_ms": latency_ms,
                    "status": status,
                    "error_code": error_code,
                }
            )


class DeterministicMockLLM:
    """Zero-cost deterministic clinical mock LLM supporting all FDIM nodes & fault injection."""

    def __init__(
        self,
        *,
        model_name: str = "mock-thoracic-reasoner",
        omit_usage_nodes: set[str] | None = None,
    ) -> None:
        self._model_name = model_name
        self._omit_usage_nodes = omit_usage_nodes or set()
        self._scripted_overrides: dict[str, list[Any]] = {}
        self.call_history: list[dict[str, Any]] = []

    def inject_response(self, node_name: str, response: Any) -> None:
        """Queue a scripted Pydantic object or Exception for a specific node_name."""
        self._scripted_overrides.setdefault(node_name, []).append(response)

    async def complete_structured[T: BaseModel](
        self,
        *,
        node_name: str,
        messages: list[dict[str, str]],
        response_schema: type[T],
        timeout_seconds: float,
    ) -> LLMCallResult[T]:
        user_text = "\n".join(m.get("content", "") for m in messages if m.get("role") == "user")
        self.call_history.append({"node_name": node_name, "user_text": user_text})

        override_queue = self._scripted_overrides.get(node_name)
        if override_queue:
            item = override_queue.pop(0)
            if isinstance(item, Exception):
                raise item
            parsed_override = (
                item if isinstance(item, response_schema) else response_schema.model_validate(item)
            )
            return self._wrap_result(node_name, parsed_override, user_text)

        parsed = self._dispatch_default(node_name, user_text, response_schema)
        return self._wrap_result(node_name, parsed, user_text)

    def _wrap_result[T: BaseModel](
        self,
        node_name: str,
        parsed: T,
        user_text: str,
    ) -> LLMCallResult[T]:
        if node_name in self._omit_usage_nodes:
            p_tok = c_tok = t_tok = None
        else:
            p_tok = max(32, len(user_text.encode("utf-8")) // 4)
            c_tok = max(16, len(parsed.model_dump_json().encode("utf-8")) // 4)
            t_tok = p_tok + c_tok
        return LLMCallResult(
            parsed=parsed,
            provider="mock",
            model_name=self._model_name,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            total_tokens=t_tok,
            latency_ms=4,
            attempt_no=1,
        )

    def _dispatch_default[T: BaseModel](
        self,
        node_name: str,
        user_text: str,
        response_schema: type[T],
    ) -> T:
        if response_schema is CompactFactExtractionResponse:
            return self._mock_m1_extract(user_text)  # type: ignore[return-value]
        if response_schema is PlanOutput:
            return self._mock_plan(user_text)  # type: ignore[return-value]
        if response_schema is ReplanDecision:
            return self._mock_replan(user_text)  # type: ignore[return-value]
        if response_schema is M3Output:
            return self._mock_m3(user_text)  # type: ignore[return-value]
        if response_schema is DiagnosticDraft:
            return self._mock_m5(user_text)  # type: ignore[return-value]
        if response_schema is M6Output:
            return self._mock_m6_fallback(user_text)  # type: ignore[return-value]
        # Generic schema support for M6 internal plan/evaluate/generate models
        return self._mock_m6_internal(node_name, user_text, response_schema)

    def _mock_m1_extract(self, user_text: str) -> CompactFactExtractionResponse:
        raw_marker = "raw_text="
        raw_text = user_text.split(raw_marker, 1)[1] if raw_marker in user_text else user_text
        candidates: list[CompactFactCandidate] = []

        patterns: list[tuple[str, str, str, str, str, str | None]] = [
            (
                "右肺上叶尖后段见一约18mm×15mm实性结节",
                "imaging_finding",
                "右肺上叶实性结节",
                "positive",
                "current",
                "18mm×15mm",
            ),
            (
                "无胸闷、胸痛、呼吸困难",
                "symptom",
                "胸闷/胸痛/呼吸困难",
                "negative",
                "current",
                None,
            ),
            (
                "外院胸部CT示右肺上叶结节14mm",
                "imaging_finding",
                "外院右肺上叶结节",
                "positive",
                "historical",
                "14mm",
            ),
            (
                "病灶A（右肺下叶）：浸润性肺腺癌",
                "pathology_finding",
                "右肺下叶浸润性肺腺癌(病灶A)",
                "positive",
                "current",
                None,
            ),
            (
                "前上纵隔见28mm×21mm类圆形软组织肿物（病灶B）",
                "imaging_finding",
                "前上纵隔占位(病灶B)",
                "positive",
                "current",
                "28mm×21mm",
            ),
            (
                "否认眼睑下垂、晨轻暮重及吞咽困难等重症肌无力表现",
                "symptom",
                "重症肌无力症状",
                "negative",
                "current",
                None,
            ),
            (
                "既往持续性房颤病史2年",
                "medical_history",
                "持续性心房颤动",
                "positive",
                "historical",
                "2年",
            ),
            (
                "左肺下叶外基底段见11mm纯磨玻璃结节",
                "imaging_finding",
                "左肺下叶纯磨玻璃结节",
                "positive",
                "current",
                "11mm",
            ),
            (
                "近2月进食干硬食物有胸骨后梗阻感",
                "symptom",
                "进行性吞咽梗阻感",
                "positive",
                "current",
                "2月",
            ),
            (
                "院外胃镜提示食管中段黏膜粗糙隆起",
                "imaging_finding",
                "食管中段黏膜粗糙隆起",
                "suspected",
                "historical",
                None,
            ),
        ]
        for quote, ftype, name, assertion, temp, val in patterns:
            if quote in raw_text:
                candidates.append(
                    CompactFactCandidate(
                        fact_type=ftype,  # type: ignore[arg-type]
                        name=name,
                        value=val,
                        assertion=assertion,  # type: ignore[arg-type]
                        temporality=temp,  # type: ignore[arg-type]
                        quote=quote,
                    )
                )
        return CompactFactExtractionResponse(candidates=candidates)

    def _mock_plan(self, user_text: str) -> PlanOutput:
        fact_ids = sorted(set(_FACT_ID_RE.findall(user_text)))
        if "病灶A" in user_text and "病灶B" in user_text:
            return PlanOutput(
                plan_revision=1,
                problem_set=[
                    ProblemItem(
                        problem_id="PROB-A",
                        title="病灶A：右肺下叶浸润性肺腺癌评估",
                        description="明确右肺下叶穿刺确诊肺腺癌的分期与术前评估要点",
                        priority="high",
                        related_fact_ids=fact_ids,
                        matched_card_ids=["THX-PC-001"],
                    ),
                    ProblemItem(
                        problem_id="PROB-B",
                        title="病灶B：前上纵隔占位性质评估",
                        description="基于胸部增强CT及重症肌无力阴性症状评估前上纵隔占位",
                        priority="high",
                        related_fact_ids=fact_ids,
                        matched_card_ids=["THX-PC-002"],
                    ),
                    ProblemItem(
                        problem_id="PROB-AB",
                        title="双病灶关系综合鉴别（双原发 vs 纵隔转移）与抗凝凝血评估",
                        description="结合病灶A与病灶B结论及指南证据判断双病灶关系并核查利伐沙班对PT干扰",
                        priority="high",
                        related_fact_ids=fact_ids,
                        matched_card_ids=["THX-PC-003", "THX-PC-004"],
                    ),
                ],
                tasks=[
                    PlanTask(
                        task_id="TASK-01",
                        problem_id="PROB-A",
                        title="评估病灶A（右肺下叶肺腺癌）",
                        tool_type="M3",
                        depends_on=[],
                        problem_card_ids=["THX-PC-001"],
                        fact_ids=fact_ids,
                    ),
                    PlanTask(
                        task_id="TASK-02",
                        problem_id="PROB-B",
                        title="评估病灶B（前上纵隔占位）",
                        tool_type="M3",
                        depends_on=[],
                        problem_card_ids=["THX-PC-002"],
                        fact_ids=fact_ids,
                    ),
                    PlanTask(
                        task_id="TASK-03",
                        problem_id="PROB-AB",
                        title="M6检索肺腺癌合并前纵隔占位鉴别与利伐沙班对PT干扰指南",
                        tool_type="M6",
                        depends_on=[],
                        problem_card_ids=["THX-PC-003", "THX-PC-004"],
                        fact_ids=fact_ids,
                    ),
                    PlanTask(
                        task_id="TASK-04",
                        problem_id="PROB-AB",
                        title="综合评估A/B双病灶关系及围手术期抗凝风险",
                        tool_type="M3",
                        depends_on=["TASK-01", "TASK-02", "TASK-03"],
                        problem_card_ids=["THX-PC-003", "THX-PC-004"],
                        fact_ids=fact_ids,
                    ),
                ],
            )

        if "食管" in user_text or "structured_clinical_data=unknown" in user_text:
            return PlanOutput(
                plan_revision=1,
                problem_set=[
                    ProblemItem(
                        problem_id="PROB-01",
                        title="食管中段占位保守评估与缺失检验核查",
                        description="检验子系统故障(unknown)状态下保守分析并列出必补项",
                        priority="high",
                        related_fact_ids=fact_ids,
                        matched_card_ids=["THX-PC-005"],
                    )
                ],
                tasks=[
                    PlanTask(
                        task_id="TASK-01",
                        problem_id="PROB-01",
                        title="M6检索食管占位分期与检验缺失临床安全原则",
                        tool_type="M6",
                        depends_on=[],
                        problem_card_ids=["THX-PC-005"],
                        fact_ids=fact_ids,
                    ),
                    PlanTask(
                        task_id="TASK-02",
                        problem_id="PROB-01",
                        title="保守评估食管中段占位并梳理待补充检查",
                        tool_type="M3",
                        depends_on=["TASK-01"],
                        problem_card_ids=["THX-PC-005"],
                        fact_ids=fact_ids,
                    ),
                ],
            )

        # Standard single-lesion (CASE-THX-001 or CASE-THX-003)
        cards = ["THX-PC-001"]
        if "latest_outpatient_record=absent" in user_text:
            cards.append("THX-PC-005")
        else:
            cards.append("THX-PC-004")

        return PlanOutput(
            plan_revision=1,
            problem_set=[
                ProblemItem(
                    problem_id="PROB-01",
                    title="肺结节性质、跨时域演变与术前分期评估",
                    description="结合胸部CT、肿瘤标志物及入院前门诊资料评估肺结节",
                    priority="high",
                    related_fact_ids=fact_ids,
                    matched_card_ids=cards,
                )
            ],
            tasks=[
                PlanTask(
                    task_id="TASK-01",
                    problem_id="PROB-01",
                    title="M6检索肺结节分期与跨时域对比指南",
                    tool_type="M6",
                    depends_on=[],
                    problem_card_ids=cards,
                    fact_ids=fact_ids,
                ),
                PlanTask(
                    task_id="TASK-02",
                    problem_id="PROB-01",
                    title="综合评估肺结节性质与术前核查事项",
                    tool_type="M3",
                    depends_on=["TASK-01"],
                    problem_card_ids=cards,
                    fact_ids=fact_ids,
                ),
            ],
        )

    def _mock_replan(self, user_text: str) -> ReplanDecision:
        if "pending_required_count=0" in user_text:
            return ReplanDecision(
                decision="synthesize",
                reason="全部必选分析与检索任务已校验完成，满足进入M5综合草稿条件。",
            )
        return ReplanDecision(
            decision="continue",
            reason="仍有待执行就绪任务，保留已完成有效产物并继续按DAG拓扑执行。",
        )

    def _mock_m3(self, user_text: str) -> M3Output:
        task_match = re.search(r"task_id=([A-Za-z0-9_-]+)", user_text)
        prob_match = re.search(r"problem_id=([A-Za-z0-9_-]+)", user_text)
        task_id = task_match.group(1) if task_match else "TASK-01"
        problem_id = prob_match.group(1) if prob_match else "PROB-01"

        visible_sources = sorted(set(_SOURCE_ID_RE.findall(user_text)))
        visible_evidences = sorted(set(_EVIDENCE_ID_RE.findall(user_text)))
        refs = (visible_sources[:2] + visible_evidences[:2]) or visible_sources[:1]

        missing: list[str] = []
        if "structured_clinical_data=unknown" in user_text:
            missing.append("本次住院结构化检验检查接口故障(unknown)，需重新核查血常规/凝血/CT报告")
        if "latest_outpatient_record=absent" in user_text:
            missing.append("入院前确无院内门诊记录(absent)，建议与患者核实院外体检影像基线")

        return M3Output(
            task_id=task_id,
            problem_id=problem_id,
            assessment=(
                f"基于隔离装配的患者事实与可见证据完成任务 {task_id} 评估；"
                "已严格区分当前与历史时序及资料可用状态，结论仅作临床辅助参考。"
            ),
            diagnostic_hypotheses=["结合胸外科规程与可见证据形成阶段性鉴别参考"],
            supporting_refs=refs,
            contradicting_refs=[],
            missing_items=missing,
            needs_rag=False,
        )

    def _mock_m5(self, user_text: str) -> DiagnosticDraft:
        allowed_sources = sorted(set(_SOURCE_ID_RE.findall(user_text)))
        allowed_evidences = sorted(set(_EVIDENCE_ID_RE.findall(user_text)))
        all_refs = allowed_sources[:3] + allowed_evidences[:2]

        missing_items: list[MissingInfoItem] = []
        if "latest_outpatient_record=absent" in user_text:
            missing_items.append(
                MissingInfoItem(
                    item="入院前最近一次门诊资料",
                    reason="data_absent",
                    details="上游接口查询完成且确认无门诊记录(absent)。",
                )
            )
        if "structured_clinical_data=unknown" in user_text:
            missing_items.append(
                MissingInfoItem(
                    item="当前住院结构化检验检查数据",
                    reason="data_unknown",
                    details="上游子系统查询失败(unknown)，不可推断为未检查或结果正常，请临床核实。",
                )
            )
        if not missing_items:
            missing_items.append(
                MissingInfoItem(
                    item="进一步病理/全身分期评估",
                    reason="clinical_followup",
                    details="建议结合PET-CT、肺功能及最终组织病理完善术前决策。",
                )
            )

        draft_sources: list[DraftSourceItem] = []
        for ref in all_refs:
            stype = "medical_evidence" if ref.startswith("EVD:") else "patient_record"
            draft_sources.append(
                DraftSourceItem(
                    ref_id=ref,
                    source_type=stype,  # type: ignore[arg-type]
                    title=f"已验证来源 {ref}",
                    excerpt=f"引用自后端白名单 {ref}",
                )
            )

        primary_refs = all_refs[:2]
        return DiagnosticDraft(
            summary="基于授权五类资料跨时域整合、PER分步分析与医学证据核验生成的胸外科临床诊断辅助草稿（仅作参考，不自动写回）。",
            main_problems=[
                DraftProblemItem(
                    problem_id="PROB-01",
                    title="胸外科核心占位/结节评估",
                    status_summary="已完成分步证据核验与时序对照",
                    ref_ids=primary_refs,
                )
            ],
            diagnostic_references=[
                DiagnosticReferenceItem(
                    diagnosis_name="结合病灶影像/病理及指南的胸外科重点诊断参考",
                    likelihood="primary",
                    rationale="综合当前住院检查与既往基线动态演变及医学指南适用条件。",
                    ref_ids=primary_refs,
                )
            ],
            supporting_evidence=[
                EvidenceClaimItem(
                    claim="已绑定本次患者真实原始记录与检索命中的指南依据。",
                    ref_ids=primary_refs,
                )
            ],
            contradicting_evidence=[],
            missing_information=missing_items,
            sources=draft_sources,
        )

    def _mock_m6_fallback(self, user_text: str) -> M6Output:
        return M6Output(
            task_id="TASK-RAG",
            queries_executed=["胸外科诊疗指南"],
            rounds_used=1,
            exit_reason="sufficient",
            answer="已检索胸外科开放指南切片。",
            evidence_chunks=[],
            evidence_ids=[],
            applicability_notes="请结合患者个体指征复核。",
            unresolved_gaps=[],
        )

    def _mock_m6_internal[T: BaseModel](
        self,
        node_name: str,
        user_text: str,
        response_schema: type[T],
    ) -> T:
        fields = set(response_schema.model_fields.keys())
        # M6 Plan output: {"queries": list[str]}
        if "queries" in fields:
            if "round=1" in user_text and "利伐沙班" in user_text:
                return response_schema.model_validate({"queries": ["利伐沙班 适应症 用法用量"]})
            if "round=2" in user_text and "利伐沙班" in user_text:
                return response_schema.model_validate(
                    {"queries": ["利伐沙班 凝血检验 PT 延长 干扰 停药窗口"]}
                )
            if "纵隔" in user_text or "双病灶" in user_text:
                return response_schema.model_validate(
                    {
                        "queries": [
                            "肺腺癌 合并 前上纵隔占位 胸腺瘤 双原发 转移鉴别",
                            "利伐沙班 PT 干扰 停药",
                        ]
                    }
                )
            if "食管" in user_text:
                return response_schema.model_validate(
                    {"queries": ["食管中段占位 分期 活检 超声内镜", "检验数据未知 临床安全原则"]}
                )
            return response_schema.model_validate(
                {"queries": ["实性肺结节 增大 CEA 分期指南", "纯磨玻璃结节 随访 手术"]}
            )

        # M6 Evaluate output: {"sufficient": bool, "evidence_gaps": list[str]}
        if "sufficient" in fields and "evidence_gaps" in fields:
            if (
                "利伐沙班" in user_text
                and "PT" in user_text
                and "EVD:RIVA-LABEL:C02" not in user_text
            ):
                return response_schema.model_validate(
                    {
                        "sufficient": False,
                        "evidence_gaps": [
                            "已命中利伐沙班适应症，但仍缺少对凝血PT检验干扰及术前停药窗口条款"
                        ],
                    }
                )
            return response_schema.model_validate({"sufficient": True, "evidence_gaps": []})

        # M6 Generate output: {"answer": str, "applicability_notes": str}
        if "answer" in fields and "applicability_notes" in fields:
            return response_schema.model_validate(
                {
                    "answer": (
                        "结合已检索命中的胸外科指南切片，已汇总相关鉴别要点、适用条件与注意事项。"
                    ),
                    "applicability_notes": (
                        "适用条件与禁忌例外已核对当前患者指征，具体诊疗由临床医生最终裁定。"
                    ),
                }
            )

        raise ValueError(f"DeterministicMockLLM has no handler for {node_name}/{response_schema}")

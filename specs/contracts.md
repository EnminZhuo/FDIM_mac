# FDIM（FM-01）接口与数据契约规范（Contracts）

> **职责边界**：本文档是全系统精确字段名、枚举值、模拟《上游五类 HIS 资料接口文档》、跨模块数据结构、HTTP/SSE API、协议接口签名、校验规则及两层错误码的唯一真实来源（Single Source of Truth）。
> 架构职责见 [design.md](design.md)，需求范围见 [proposal.md](proposal.md)。所有 Pydantic v2 模型均须启用 `extra="forbid"`（除非明确声明透传扩展字典）以防止静默字段拼写漂移。

---

## 1. 上游五类 HIS 资料接口文档（模拟上游数据团队交付契约）

> **协作定位**：本节模拟上游数据团队向 FM-01 交付的只读 HTTP 接口文档。本地重构阶段 `infra/his_client.py` 中的 `SeedMockHISClient` 严格按本契约提供响应，`domain/his.py` 严格按本契约执行消费与三层校验；未来对接医院真实上游网关时仅替换 HTTP 实现。

### 1.1 通用认证头与隔离约定
- **必传请求头**：
  - `Authorization: Bearer <workstation_token>`（院内工作站会话令牌，**严禁记录进日志、报错或数据库**）
  - `X-Actor-Id: <doctor_id>`（当前登录医生标识）
  - `X-Department-Code: <dept_code>`（当前科室编码，首期示例 `THORACIC_SURGERY`）
  - `X-Request-Id: <uuid>`（全链路请求追踪 ID）
- **通用只读端点清单**：

| 序号 | 资料类别（`HISCategory`） | 只读接口路径 | 语义范围 |
| :--- | :--- | :--- | :--- |
| 1 | `patient_demographics` | `GET /upstream/his/v1/patients/{patient_id}/demographics` | 患者基本资料（年龄、性别、民族、血型等） |
| 2 | `encounter_info` | `GET /upstream/his/v1/patients/{patient_id}/encounters/{encounter_id}` | 当前住院批次基础信息（入院时间、科室、主治医师等） |
| 3 | `structured_clinical_data` | `GET /upstream/his/v1/patients/{patient_id}/encounters/{encounter_id}/structured-clinical-data` | 当前住院结构化临床数据（检验、生命体征、既有诊断、医嘱、检查文字报告） |
| 4 | `clinical_documents` | `GET /upstream/his/v1/patients/{patient_id}/encounters/{encounter_id}/clinical-documents` | 当前住院非结构化病历文书（入院/病程/手术/会诊/出院记录正文） |
| 5 | `latest_outpatient_record` | `GET /upstream/his/v1/patients/{patient_id}/encounters/{encounter_id}/latest-outpatient-record` | **本次住院前最近一次门诊资料**（背景、门诊诊断、检查与处方；**绝非上次住院记录**） |

### 1.2 上游统一响应信封（`UpstreamHISEnvelope`）
```json
{
  "request_id": "req-20261206-001",
  "patient_id": "PAT-001",
  "encounter_id": "ENC-2026-001",
  "category": "latest_outpatient_record",
  "query_status": "completed",
  "error_code": null,
  "error_message": null,
  "fetched_at": "2026-12-06T10:00:00+08:00",
  "records": []
}
```
- `query_status`: `Literal["completed", "failed", "partial", "timeout"]`
- `category`: `Literal["patient_demographics", "encounter_info", "structured_clinical_data", "clinical_documents", "latest_outpatient_record"]`
- `encounter_id`: 第 1 类（`patient_demographics`）允许为 `null`；第 2～5 类必须非空且严格匹配请求的 `encounter_id`。

### 1.3 五类记录核心字段约定（`records[]` 元素结构）
每条记录均必须携带 `record_id: str` 与 `patient_id: str`（第 2～4 类必须携带 `encounter_id: str`）：
1. **`patient_demographics`**：`record_id`, `patient_id`, `sex: Literal["M", "F", "U"]`, `age_years: int`, `ethnicity: str | None`, `blood_type: str | None`, `smoking_history: str | None`, `allergies: list[str]`。
2. **`encounter_info`**：`record_id`, `patient_id`, `encounter_id`, `admission_time: datetime`, `department: str`, `attending_physician: str | None`, `chief_complaint: str | None`, `admission_diagnosis: str | None`。
3. **`structured_clinical_data`**：单条记录由 `subtype: Literal["lab", "vital", "diagnosis", "order", "exam_report"]` 区分：
   - 通用字段：`record_id`, `patient_id`, `encounter_id`, `subtype`, `item_name: str`, `event_time: datetime | None`, `recorded_at: datetime`；
   - `lab / vital`：`value: str`, `unit: str | None`, `reference_range: str | None`, `abnormal_flag: Literal["H", "L", "N", "unknown"] | None`；
   - `diagnosis`：`icd_code: str | None`, `diagnosis_text: str`, `diagnosis_status: Literal["confirmed", "suspected", "ruled_out"]`；
   - `order`：`order_type: str`, `drug_or_item: str`, `dosage: str | None`, `frequency: str | None`, `status: str`；
   - `exam_report`（CT/MRI/DR/病理文字报告，非原始影像）：`modality: str`, `findings: str`, `impression: str`。
4. **`clinical_documents`**：`record_id`, `patient_id`, `encounter_id`, `doc_type: Literal["admission_note", "progress_note", "operation_note", "consultation_note", "discharge_note"]`, `title: str`, `content: str`, `event_time: datetime | None`, `recorded_at: datetime`。
5. **`latest_outpatient_record`**：`record_id`, `patient_id`, `encounter_id`（关联的本次住院批次）, `outpatient_visit_id: str`, `visit_time: datetime`（必须早于或等于当前入院时间）, `department: str`, `chief_complaint: str | None`, `outpatient_diagnoses: list[str]`, `exam_summaries: list[str]`, `prescriptions: list[str]`, `note_text: str | None`。

### 1.4 三层检查点判定矩阵与内部聚合契约（`HISCategoryResult` / `PatientDataBundle`）
`domain/his.py` 按下列真值表确定每类资料的 `data_status: Literal["present", "absent", "unknown"]`：

| 检查点 | 条件 | 判定结果 `data_status` | 内部错误码 / 行为 |
| :--- | :--- | :--- | :--- |
| 第 1 层（认证/越权） | HTTP 401/403，或返回体 `patient_id`/`encounter_id` 与请求不一致 | **阻断整次运行** | `UNAUTHORIZED` / `PATIENT_SCOPE_MISMATCH` |
| 第 1 层（传输故障） | 网络超时、断网、HTTP 429/5xx（有限重试耗尽） | `unknown` | `DATA_UNAVAILABLE` |
| 第 2 层（业务/契约） | HTTP 200 但 `query_status != "completed"` 或 Pydantic 校验失败 | `unknown` | `DATA_UNAVAILABLE` / `OUTPUT_SCHEMA_INVALID` |
| 第 3 层（确无资料） | HTTP 200 且 `query_status == "completed"` 且 Schema 合法且 `records == []` | `absent` | 无错（如实传递确无资料） |
| 第 3 层（有资料） | HTTP 200 且 `query_status == "completed"` 且 Schema 合法且 `len(records) > 0` | `present` | 无错，生成确定性 `source_id` |

- **确定性 `source_id` 命名规则**：`SRC:{category}:{record_id}`（由后端代码统一生成并强绑定 `patient_id + encounter_id`）。
- **`PatientDataBundle`**：包含 `patient_id`, `encounter_id`, `fetched_at`, `categories: dict[HISCategory, HISCategoryResult]`, `sources: list[SourceRecord]`。其中若必需基础类别（`patient_demographics` 或 `encounter_info`）归属不匹配则直接阻断；若仅某类资料 `unknown`，标明 `status_reason` 并允许进入后续流程（由下游显式列入待补充项，绝不断言“未查/无病史”）。

---

## 2. M1 临床事实统一契约（M1 v2 冻结）

### 2.1 枚举定义（Python `Literal` 硬约束）
```python
FactType = Literal[
    "symptom",           # 症状
    "sign",              # 体征
    "diagnosis",         # 诊断
    "lab_result",        # 检验结果
    "imaging_finding",   # 影像文字所见/印象
    "pathology_finding", # 病理所见/结论
    "procedure",         # 手术/有创操作
    "medication",        # 用药/处方/医嘱药物
    "medical_history",   # 既往史/手术史/门诊病史
    "risk_factor",       # 危险因素（吸烟史、家族史、过敏史等）
]

Assertion = Literal["positive", "negative", "suspected", "unknown"]
Temporality = Literal["current", "historical", "unknown"]
ExtractionPath = Literal["code_mapped", "llm_extracted"]
```

### 2.2 顶层结构（`ClinicalFactBundle`，固定 5 字段）
1. `patient_profile`: `PatientProfile`（`patient_id`, `sex`, `age_years`, `ethnicity`, `blood_type`, `allergies`）
2. `encounters`: `list[EncounterSummary]`（包含当前住院记录及（若存在）入院前最近一次门诊摘要，标明 `encounter_kind: Literal["inpatient_current", "outpatient_latest"]`）
3. `facts`: `list[ClinicalFact]`
4. `sources`: `list[SourceRecord]`（每条包含 `source_id`, `category`, `record_id`, `patient_id`, `encounter_id`, `title`, `raw_text`, `event_time`, `recorded_at`）
5. `processing`: `M1ProcessingSummary`（`code_mapped_count`, `llm_extracted_count`, `rejected_quote_count`, `repaired_count`, `warnings: list[str]`）

### 2.3 单条事实（`ClinicalFact`）与紧凑候选（`CompactFactCandidate`）
- **`ClinicalFact`**：
  - `fact_id: str`（确定性编号 `FACT-0001`）
  - `patient_id: str`、`encounter_id: str`（代码强绑定，非模型填写）
  - `fact_type: FactType`
  - `name: str`（标准化临床概念名称）
  - `value: str | None`、`unit: str | None`、`reference_range: str | None`
  - `assertion: Assertion`
  - `temporality: Temporality`
  - `event_time: datetime | None`（临床事件实际发生时间）
  - `recorded_at: datetime | None`（记录/报告出具时间）
  - `source_id: str`（必须存在于 `sources[]`）
  - `quote: str`（对 `llm_extracted` 必须满足**连续原文子串校验**：`quote.strip()` 在对应 `SourceRecord.raw_text` 中精确连续出现；违者报 `M1_NON_CONTIGUOUS_QUOTE`）
  - `extraction_path: ExtractionPath`
- **`CompactFactCandidate`**（M1 模型输出紧凑契约，降低输出 Token 膨胀）：仅要求模型输出 `fact_type`, `name`, `value`, `unit`, `assertion`, `temporality`, `event_time`, `quote`，其余 `fact_id / patient_id / encounter_id / source_id / recorded_at / extraction_path` 全部由代码回填展开。

---

## 3. PER 主控、M3、M6、M7 与 Harness 内部契约

### 3.1 Plan 与 Replan 契约
- **`ProblemItem`**：`problem_id: str`（如 `PROB-01`）, `title: str`, `description: str`, `priority: Literal["high", "medium", "low"]`, `related_fact_ids: list[str]`, `matched_card_ids: list[str]`。
- **`PlanTask`**：
  - `task_id: str`（如 `TASK-01`）
  - `problem_id: str`
  - `title: str`
  - `tool_type: Literal["M3", "M6", "M7"]`（工具白名单硬枚举）
  - `depends_on: list[str]`（依赖的 `task_id` 列表，后端执行拓扑排序检测无环，成环报 `DEPENDENCY_CYCLE`）
  - `problem_card_ids: list[str]`（Execute 阶段按 ID 渐进披露加载）
  - `fact_ids: list[str]`（上下文隔离取数键）
  - `required: bool = True`
  - `status: Literal["pending", "running", "completed", "failed", "skipped"] = "pending"`
- **`PlanOutput`**：`plan_revision: int`（初版为 `1`）, `problem_set: list[ProblemItem]`, `tasks: list[PlanTask]`。
- **`ReplanDecision`**：
  - `decision: Literal["continue", "update", "synthesize"]`
  - `reason: str`
  - `updated_tasks: list[PlanTask] | None = None`（仅 `update` 时填写；合并规则：已 `completed` 任务及其产物默认原样保留，仅可修订/追加未完成任务，且整图必须继续无环）
  - `drop_task_ids: list[str] = []`（仅允许取消 `pending` 的非必选或已冗余任务）

### 3.2 M3 诊断分析契约
- **`M3Input`**（由 Harness 隔离装配）：`task_id`, `problem: ProblemItem`, `facts: list[ClinicalFact]`, `upstream_outputs: list[M3Output | M6Output | M7Output]`, `problem_cards: list[SkillProblemCard]`, `category_statuses: dict[HISCategory, DataStatus]`。
- **`M3Output`**：
  - `task_id: str`、`problem_id: str`
  - `assessment: str`（结构化分析结论）
  - `diagnostic_hypotheses: list[str]`
  - `supporting_refs: list[str]`（引用必须属于输入可见的 `source_id` 或 `evidence_id`；越界报 `M3_INVALID_REFERENCE`）
  - `contradicting_refs: list[str]`（同上硬校验）
  - `missing_items: list[str]`
  - `needs_rag: bool = False`、`rag_query_hint: str | None = None`

### 3.3 M6 Agentic RAG 检索子 Agent 契约
- **`M6Input`**：`task_id`, `clinical_question: str`, `patient_context_summary: str`, `department: str`, `max_rounds: int = 3`, `max_queries_per_round: int = 2`, `top_k: int = 5`。
- **`M6EvidenceChunk`**：
  - `evidence_id: str`（格式 `EVD:{doc_id}:{chunk_id}`，命中后由后端注册入全局 `allowed_refs`）
  - `doc_id: str`、`doc_title: str`、`section: str`、`content: str`
  - `applicability_conditions: list[str]`、`exceptions: list[str]`
  - `score: float`
- **`M6Output`**：
  - `task_id: str`
  - `queries_executed: list[str]`
  - `rounds_used: int`（`1 <= rounds_used <= 3`）
  - `exit_reason: Literal["sufficient", "max_rounds", "no_progress", "budget_exhausted"]`
  - `answer: str`
  - `evidence_chunks: list[M6EvidenceChunk]`
  - `evidence_ids: list[str]`（必须与 `evidence_chunks` 一致）
  - `applicability_notes: str`
  - `unresolved_gaps: list[str]`

### 3.4 M7 影像分析预留接口契约（Stub）
- **`M7Input`**：`task_id: str`, `patient_id: str`, `encounter_id: str`, `study_ref: str | None`, `clinical_question: str`。
- **`M7Output`**：`task_id: str`, `status: Literal["not_implemented_stub"] = "not_implemented_stub"`, `message: str`, `findings: list[str] = []`。

### 3.5 Harness 五段式上下文与预算审计契约（`HarnessContextPacket`）
- `sections`: 有序五段字典 `{ "instructions": str, "problem_and_patient": str, "procedures": str, "output_schema": str, "examples": str }`
- `max_bytes: int`（默认 `120_000`）
- `original_bytes: int`、`final_bytes: int`
- `trimmed_steps: list[Literal["drop_examples", "deduplicate_redundancy"]]`
- `skills_version_hash: str`（加载的所有四层 Skills 文件 SHA-256 组合摘要）

---

## 4. M5 七栏诊断辅助草稿契约与 `allowed_refs` 硬校验

### 4.1 七栏草稿模型（`DiagnosticDraft`）
固定 7 个顶层必填字段，缺一即触发 `OUTPUT_SCHEMA_INVALID`：
1. `summary: str`（病情摘要，含跨时域关键进展）
2. `main_problems: list[DraftProblemItem]`（`problem_id`, `title`, `status_summary`, `ref_ids: list[str]`）
3. `diagnostic_references: list[DiagnosticReferenceItem]`（`diagnosis_name`, `likelihood: Literal["primary", "differential", "to_rule_out"]`, `rationale`, `ref_ids: list[str]`）
4. `supporting_evidence: list[EvidenceClaimItem]`（`claim: str`, `ref_ids: list[str]`）
5. `contradicting_evidence: list[EvidenceClaimItem]`（`claim: str`, `ref_ids: list[str]`）
6. `missing_information: list[MissingInfoItem]`（`item: str`, `reason: Literal["data_absent", "data_unknown", "evidence_gap", "clinical_followup"]`, `details: str`）
7. `sources: list[DraftSourceItem]`（`ref_id: str`, `source_type: Literal["patient_record", "medical_evidence"]`, `title: str`, `excerpt: str`）

### 4.2 全局 `allowed_refs` 硬校验规则
- **允许集合构建（由后端确定性代码生成）**：
  $$\text{allowed\_refs} = \{s.\text{source\_id} \mid s \in \text{state.sources}\} \cup \{e.\text{evidence\_id} \mid e \in \text{state.m6\_evidence}\}$$
- **严格排除**：分层 Skills 与问题卡目录 ID（如 `THX-PC-001`、`NCI-TET`、`NCI-NSCLC`）**绝不加入 `allowed_refs`**。
- **硬校验规则**：
  1. 草稿中 `main_problems[].ref_ids`、`diagnostic_references[].ref_ids`、`supporting_evidence[].ref_ids`、`contradicting_evidence[].ref_ids` 与 `sources[].ref_id` 内的每一个 `ref_id` 必须满足 `ref_id in allowed_refs`；
  2. 所有正文栏目引用的 `ref_id` 必须同时在 `sources[]` 中有对应条目；
  3. 任意违规立即抛出 `M5_INVALID_SOURCE_REFERENCE`（附带越界 `invalid_refs` 列表），触发至多 1 次受控修复；修复后仍违规立即阻断发布，草稿不落入已发布字段。

---

## 5. FastAPI 对外 HTTP / SSE 接口契约

### 5.1 统一响应信封（`ApiResponse[T]`）
```json
{
  "code": "OK",
  "message": "success",
  "request_id": "req-uuid",
  "data": {}
}
```

### 5.2 接口端点一览
| 方法与路径 | 状态码 | 请求体 / 查询参数 | 返回 `data` 核心字段 |
| :--- | :--- | :--- | :--- |
| `POST /api/v1/diagnostic-runs` | `202` | Header: `Authorization`, `X-Actor-Id`, `X-Department-Code`；Body: `{ "patient_id": str, "encounter_id": str, "department": str = "thoracic_surgery" }` | `{ "run_id": str, "status": "queued", "detail_url": str, "events_url": str, "record_url": str }` |
| `GET /api/v1/diagnostic-runs/{run_id}` | `200` | Path: `run_id` | `{ "run_id", "patient_id", "encounter_id", "status", "category_statuses", "draft": DiagnosticDraft \| null, "error_code": str \| null, "error_message": str \| null }`（**未通过发布门禁前 `draft` 恒为 `null`**） |
| `GET /api/v1/diagnostic-runs/{run_id}/events` | `200` | `Accept: text/event-stream` | SSE 事件流（见 5.3） |
| `GET /api/v1/records` | `200` | Query: `patient_id?`, `encounter_id?`, `status?`, `limit=20`, `offset=0` | `{ "items": list[RunRecordSummary], "total": int }` |
| `GET /api/v1/records/{run_id}` | `200` | Path: `run_id` | `{ "run": RunRecordDetail, "steps": list[StepRecord], "usage": list[UsageRecord], "evaluations": list[EvaluationRecord] }` |
| `GET /api/v1/seed-cases` | `200` | Header: 认证头 | `{ "items": list[{ "case_id", "patient_id", "encounter_id", "description" }] }`（仅本地模拟种子模式供联调下拉选择） |
| `GET /health` | `200` | 无 | `{ "status": "ok" }` |

### 5.3 SSE 事件契约（`/events`）
每条 SSE 事件使用标准 `event: <event_type>\ndata: <json>\n\n` 格式，`data` 统一含 `run_id`, `event_type`, `timestamp`, `step_execution_id?`, `payload`：
- 合法 `event_type` 枚举：`run_queued`、`his_fetched`、`m1_completed`、`plan_created`、`task_started`、`task_completed`、`replan_decided`、`draft_published`、`run_failed`。
- **安全约束**：`draft_published` 仅在七栏草稿通过硬校验并提交数据库事务后发出，且事件仅携带就绪元数据（`run_id`, `draft_ready: true`, `detail_url`），**绝不推送未校验草稿片段**。

---

## 6. 两层错误码与处理策略契约

### 6.1 外层 HTTP 错误映射
| HTTP 状态码 | 对外 `code` | 适用场景 |
| :--- | :--- | :--- |
| `200` / `202` | `OK` / `ACCEPTED` | 同步查询成功 / 异步任务受理成功 |
| `400` / `422` | `INVALID_REQUEST` | 入参缺失、类型非法 |
| `401` | `UNAUTHORIZED` | 缺少或无效认证头（响应绝不回显原始 Token） |
| `403` | `FORBIDDEN` | 患者/住院范围越权或 `PATIENT_SCOPE_MISMATCH` |
| `404` | `NOT_FOUND` | `run_id` 不存在 |
| `502` / `503` | `UPSTREAM_UNAVAILABLE` | 关键依赖服务不可用 |
| `422` / `500` | `RUN_BLOCKED` / `INTERNAL_ERROR` | 运行因业务硬校验阻断或未捕获内部异常 |

### 6.2 内层精确业务错误码（`InternalErrorCode`）
| 错误码 | 触发模块 | 触发条件 | 默认恢复策略 |
| :--- | :--- | :--- | :--- |
| `MODEL_TRANSPORT_ERROR` | `infra/llm` | HTTP 连接失败、429、5xx | 指数退避重试（≤ 2 次，独立记账），耗尽后阻断 |
| `MODEL_TIMEOUT` | `infra/llm` | 触发单次读超时或**请求总时长超时（wall-clock）** | 同上（≤ 2 次重试），耗尽后阻断 |
| `OUTPUT_SCHEMA_INVALID` | M1 / Plan / M3 / Replan / M5 | 输出 JSON 无法解析或 Pydantic 校验失败 | 带校验错因受控修复 **1 次**；仍失败则阻断 |
| `CONTEXT_BUDGET_EXCEEDED` | `domain/harness` | 裁剪样例与冗余后仍超过 120,000 UTF-8 字节上限 | **立即阻断**（绝不静默截断） |
| `DEPENDENCY_CYCLE` | `domain/orchestrator` | Plan / Replan 输出任务图存在环或引用不存在的 `depends_on` | 带错因修复 **1 次**；仍失败则阻断 |
| `M1_NON_CONTIGUOUS_QUOTE` | `domain/m1` | 抽取结果的 `quote` 非对应原文连续子串 | 带错因修复 **1 次**；仍失败剔除该候选并写警告 |
| `M3_INVALID_REFERENCE` | `domain/m3` | M3 输出引用了超出当前任务可见范围的 ID | 带错因修复 **1 次**；仍失败则该任务失败阻断 |
| `M5_INVALID_SOURCE_REFERENCE` | `domain/m5` | 七栏草稿出现不在 `allowed_refs` 内的引用（如问题卡 ID） | 带越界列表修复 **1 次**；仍失败**阻断发布** |
| `DATA_UNAVAILABLE` | `domain/his` | 上游 HIS 某类接口传输失败、超时或业务状态非 `completed` | 对应类别标 `unknown`，透传至下游可控降级 |
| `PATIENT_SCOPE_MISMATCH` | `domain/his` | 上游返回体的 `patient_id` / `encounter_id` 与请求不一致 | **立即阻断**（映射对外 `403 FORBIDDEN`） |
| `TOOL_NOT_ALLOWED` | `domain/harness` | 计划尝试调用 `M3 / M6 / M7` 之外的工具 | **立即阻断** |
| `REPLAN_SYNTHESIZE_REJECTED` | `domain/orchestrator` | Replan 请求 `synthesize` 但仍有未完成必选任务 | 代码驳回，强制回退 Execute 继续执行 |

---

## 7. 抽象协议签名约定（`core/protocols.py`）

为保证 `domain/` 与 `infra/` 完全解耦（遵守 `ADR-002` 单向依赖），以下 5 个异步/同步 Protocol 为唯一跨层端口：
1. **`LLMClient`**（async）：`complete_structured(node_name: str, messages: list[dict[str, str]], response_schema: type[T], timeout_seconds: float) -> LLMCallResult[T]`；返回体 `LLMCallResult` 必须包含 `parsed: T`, `provider: str`, `model_name: str`, `prompt_tokens: int | None`, `completion_tokens: int | None`, `total_tokens: int | None`（未提供时为 `None`，绝不填 `0`）, `latency_ms: int`。
2. **`Embedder`**（async/sync）：`embed_texts(texts: list[str]) -> list[list[float]]`。
3. **`Reranker`**（async/sync）：`rerank(query: str, documents: list[str], top_k: int) -> list[tuple[int, float]]`（返回 `(原索引, 相关性得分)` 降序列表）。
4. **`HISUpstreamClient`**（async）：`fetch_category(category: HISCategory, patient_id: str, encounter_id: str, auth: AuthContext) -> tuple[int, dict[str, Any]]`（返回 `(http_status, raw_json_body)`，由 `domain/his.py` 统一执行三层契约检查点）。
5. **`TraceRecorder`**（async）：面向 4 表留档的持久化记录端口，供 `domain/orchestrator.py` 与 `domain/evaluation.py` 调用而不直接依赖 SQLAlchemy；提供 `record_run_start / record_run_update / record_step / record_usage / record_evaluation` 方法，由 `infra/persistence/recorder.py` 实现 `SQLAlchemyTraceRecorder`（纯内存单测可注入 `NoopTraceRecorder`）。

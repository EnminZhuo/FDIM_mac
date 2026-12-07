# FDIM（FM-01）原子开发任务清单（Tasks）

> **执行纪律**：
> 1. 严格遵循**单任务闭环**：每次仅执行用户明确指定的单个任务（如只做 `T1`，绝不顺手推进 `T2`）。
> 2. 执行单任务时遵循**上下文克制**：仅召回 ① [AGENTS.md](../AGENTS.md) 红线；② 本任务定义及所引用的规范章节；③ 前置已完成的相关源码。
> 3. 固定验收节奏：**先写/对齐 pytest 验收测试 → 最小实现 → `uv run pytest` 与 `uv run ruff check/format` 全绿 → 将对应任务状态改为 `DONE` → 提示用户 Git 提交**。

---

## 任务依赖总览

```mermaid
flowchart LR
    T1["T1 脚手架与基础配置"] --> T2["T2 数据契约与抽象协议"]
    T2 --> T3["T3 种子病例与HIS三层校验"]
    T3 --> T4["T4 M1双路径抽取与回源校验"]
    T2 --> T5["T5 四层Skills与渐进披露"]
    T5 --> T6["T6 Harness隔离与120K预算"]
    T2 --> T7["T7 Mock/HTTP模型与检索适配器"]
    T5 --> T7
    T6 --> T8["T8 M6 Agentic RAG子循环"]
    T7 --> T8
    T6 --> T9["T9 M3/M5硬校验与M7 Stub"]
    T8 --> T9
    T2 --> T10["T10 4表持久化与TraceRecorder"]
    T4 --> T11["T11 LangGraph PER主控编排"]
    T6 --> T11
    T9 --> T11
    T10 --> T11
    T11 --> T12["T12 FastAPI(202/SSE/records)+评测+E2E"]
```

| 任务 ID | 标题 | 前置依赖 | 状态 |
| :--- | :--- | :--- | :--- |
| `T1` | 工程脚手架、Git/uv 工具链与核心配置/错误码 | 无 | `DONE` |
| `T2` | 全系统 Pydantic v2 数据契约与抽象 Protocol | `T1` | `DONE` |
| `T3` | 精简高覆盖种子病例、模拟上游 HIS 客户端与三层检查点 | `T2` | `DONE` |
| `T4` | M1 临床事实整理（字段双路径、双时间分离与连续原文回源） | `T3` | `DONE` |
| `T5` | 四层分层 Skills 资产与目录索引渐进披露加载器 | `T2` | `DONE` |
| `T6` | Harness 治理层（按 ID 隔离、120K 字节预算裁剪与白名单） | `T2, T5` | `DONE` |
| `T7` | 模型与检索适配器（确定性 Mock / OpenAI-compatible 含总时长超时 / 指南切片库） | `T2, T5` | `DONE` |
| `T8` | M6 Agentic RAG 四阶段子图（BM25 + 向量 + RRF + 重排 + 缺口补查） | `T6, T7` | `DONE` |
| `T9` | M3 诊断分析、M5 七栏草稿与 `allowed_refs` 硬校验门禁、M7 Stub | `T6, T8` | `DONE` |
| `T10` | 4 表方言中立持久化（SQLAlchemy 2.0 Async + Alembic）与 `TraceRecorder` | `T2` | `DONE` |
| `T11` | LangGraph PER 主控状态图全链路编排与 4 表留档串联 | `T3, T4, T6, T7, T8, T9, T10` | `DONE` |
| `T12` | FastAPI 异步交付（`202`/SSE/`/records`）、离线评测底座与全链路验收 | `T10, T11` | `DONE` |
| `T13` | 轻量 Vue 3 + Vite 临床联调测试工作台与前端接入验证 | `T12` | `DONE` |

---

## 原子任务明细

### T1：工程脚手架、Git/uv 工具链与核心配置/错误码
- **状态**：`DONE`
- **前置依赖**：无
- **参考规范**：[design.md](design.md) §2、[contracts.md](contracts.md) §6、[decisions.md](decisions.md) `ADR-002 / ADR-009`
- **输入 / 输出**：
  - 输入：规范目录与依赖约定。
  - 输出：
    - `git init` 初始化仓库与 `.gitignore`；
    - `pyproject.toml`（锁定 `Python 3.12`、`langgraph`、`fastapi`、`uvicorn`、`pydantic`、`pydantic-settings`、`sqlalchemy`、`aiosqlite`、`alembic`、`httpx`、`rank-bm25`、`pytest`、`pytest-asyncio`、`ruff`）；
    - 四层空包骨架 `src/fdim/{core,domain,infra,api}/__init__.py`；
    - `src/fdim/core/config.py`（默认 SQLite DSN、`MAX_CONTEXT_BYTES=120_000`、超时与后端模式开关）；
    - `src/fdim/core/errors.py`（12 个 `InternalErrorCode` 枚举、领域异常类与对外 HTTP 状态码/错误码映射表）；
    - `tests/test_foundation.py`。
- **关键边界**：
  - 强制依赖 `Python 3.12`（通过 `uv` 管理，规避本机 3.15 预编译包风险）；
  - 错误序列化函数严禁泄露任何原始认证头或 Token 字段。
- **验收测试标准**：
  - `uv sync --dev` 成功生成锁文件与 `.venv`；
  - `uv run pytest tests/test_foundation.py -v` 通过：验证配置默认值、12 个内层错误码与外层 HTTP 映射 100% 匹配 [contracts.md](contracts.md) §6；
  - `uv run ruff check src tests` 与 `uv run ruff format --check src tests` 全绿。

---

### T2：全系统 Pydantic v2 数据契约与抽象 Protocol
- **状态**：`DONE`
- **前置依赖**：`T1`
- **参考规范**：[contracts.md](contracts.md) §1～§7、[design.md](design.md) §2
- **输入 / 输出**：
  - 输入：`T1` 基础包与错误定义。
  - 输出：
    - `src/fdim/core/schemas/his.py`（`HISCategory`、`UpstreamHISEnvelope`、五类记录模型、`HISCategoryResult`、`PatientDataBundle`、`SourceRecord`）；
    - `src/fdim/core/schemas/facts.py`（10 类 `Literal` `FactType`、4 类 `Assertion`、3 类 `Temporality`、`ClinicalFact`、`CompactFactCandidate`、`ClinicalFactBundle`）；
    - `src/fdim/core/schemas/workflow.py`（`ProblemItem`、`PlanTask`、`PlanOutput`、`ReplanDecision`、`M3Input/Output`、`M6Input/EvidenceChunk/Output`、`M7Input/Output`、`HarnessContextPacket`、`DiagnosticDraft` 七栏模型）；
    - `src/fdim/core/schemas/api.py`（`AuthContext`、`ApiResponse[T]`、请求/响应/SSE/Records 模型）；
    - `src/fdim/core/protocols.py`（`LLMClient`、`LLMCallResult`、`Embedder`、`Reranker`、`HISUpstreamClient`、`TraceRecorder`）；
    - `tests/test_contracts.py`。
- **关键边界**：
  - 所有核心契约模型启用 `extra="forbid"`；
  - 第 5 类资料字段语义明确为入院前最近一次门诊；
  - `LLMCallResult` 的 Token 字段类型为 `int | None`，缺省为 `None` 绝不为 `0`。
- **验收测试标准**：
  - `uv run pytest tests/test_contracts.py -v` 全绿：覆盖非法枚举拒绝、多余未知字段拒绝、七栏草稿缺任一栏目即校验失败、`LLMCallResult` 缺失 Token 保留 `None`、`core/` 零外部框架（FastAPI/SQLAlchemy/httpx）导入检查；
  - `ruff check/format` 全绿。

---

### T3：精简高覆盖种子病例、模拟上游 HIS 客户端与三层检查点
- **状态**：`DONE`
- **前置依赖**：`T2`
- **参考规范**：[contracts.md](contracts.md) §1、[design.md](design.md) §3.1 & §5、[proposal.md](proposal.md) §1.3 & §3 约束 2/3
- **输入 / 输出**：
  - 输入：`T2` HIS 契约与 `HISUpstreamClient` Protocol。
  - 输出：
    - `data/seed/cases/` 下 4 例高覆盖胸外科合成病例 JSON（`CASE-THX-001` 标准单病灶含跨时域门诊与否定原文、`CASE-THX-002` 双病灶前置依赖 [病灶 A 有病理 + 病灶 B 仅影像]、`CASE-THX-003` 入院前无门诊确无 `absent`、`CASE-THX-004` 结构化检验接口故障/超时 `unknown`）；
    - `src/fdim/infra/his_client.py`（严格按模拟《上游五类 HIS 资料接口文档》实现 `SeedMockHISClient`，支持可配置故障/越界响应注入）；
    - `src/fdim/domain/his.py`（五类并发/顺序拉取、传输重试、三层契约检查点、患者/住院归属强绑定、`SRC:{category}:{record_id}` 确定性编号生成）；
    - `tests/test_his.py`。
- **关键边界**：
  - 严分 `absent`（仅 HTTP 200 + `completed` + Schema 合法 + `records=[]`）与 `unknown`（任何传输失败、非 `completed` 或 Schema 违规）；
  - 上游返回 `patient_id` 或 `encounter_id` 与请求不一致立即抛 `PATIENT_SCOPE_MISMATCH` 阻断；HTTP 401/403 立即阻断；
  - 严禁在异常或结果中记录原始 `Authorization` 令牌。
- **验收测试标准**：
  - `uv run pytest tests/test_his.py -v` 全绿：完整覆盖 4 例种子病例、HTTP 200 + `query_status="failed"` 标 `unknown`、畸形 Schema 标 `unknown`、归属不匹配触发 `PATIENT_SCOPE_MISMATCH`、401 阻断且报错不含原始 Token；
  - `ruff check/format` 全绿。

---

### T4：M1 临床事实整理（字段双路径、双时间分离与连续原文回源）
- **状态**：`DONE`
- **前置依赖**：`T3`
- **参考规范**：[contracts.md](contracts.md) §2、[design.md](design.md) §3.2、[decisions.md](decisions.md) `ADR-004`
- **输入 / 输出**：
  - 输入：`PatientDataBundle` 与 `LLMClient` Protocol。
  - 输出：
    - `src/fdim/domain/m1.py`（结构化字段代码直映器、自由文本 `CompactFactCandidate` 抽取与展开器、双时间归一、连续原文子串回源校验器与受控修复 1 次逻辑）；
    - `tests/test_m1.py`。
- **关键边界**：
  - 结构化检验/体征/诊断/医嘱/处方绝不调用 `LLMClient`（`extraction_path="code_mapped"`）；
  - 自由文本路径每条候选事实的 `quote.strip()` 必须为对应 `SourceRecord.raw_text` 的精确连续子串；非连续改写（如将“无胸闷、胸痛、呼吸困难”篡改为“无胸痛”）触发 `M1_NON_CONTIGUOUS_QUOTE`，允许带错因修复 1 次，仍失败则剔除并计入 `processing.rejected_quote_count` 与 `warnings`；
  - `patient_id / encounter_id / source_id / fact_id` 全部由代码强绑定回填。
- **验收测试标准**：
  - `uv run pytest tests/test_m1.py -v` 全绿：验证结构化字段零 LLM 调用且数值/单位 100% 保留、双时间 `event_time / recorded_at` 分离、篡改原文被拦截（修复成功路径 + 修复仍失败剔除告警路径）、归属强绑定；
  - `ruff check/format` 全绿。

---

### T5：四层分层 Skills 资产与目录索引渐进披露加载器
- **状态**：`DONE`
- **前置依赖**：`T2`
- **参考规范**：[design.md](design.md) §5、[decisions.md](decisions.md) `ADR-005 / ADR-009`
- **输入 / 输出**：
  - 输入：四层 Skills 目录规范与 5 张胸外科问题卡规划。
  - 输出：
    - `skills/global/clinical_safety.md`；
    - `skills/node/{m1_extract,per_plan,m3_analyze,per_replan,m5_synthesize,m6_rag}.md`；
    - `skills/department/thoracic_surgery/general.md`；
    - `skills/department/thoracic_surgery/problem_cards/{catalog.json,THX-PC-001.md..THX-PC-005.md}`（覆盖单病灶、纵隔/胸腺占位、**双病灶关系综合前置依赖**、跨时域异常/合并症、缺失与接口异常保守核查）；
    - `src/fdim/domain/skills.py`（分层加载器、Plan 目录索引读取、Execute 按 `problem_card_ids` 渐进披露正文、确定性 SHA-256 版本 Hash）；
    - `tests/test_skills.py`。
- **关键边界**：
  - 目录索引 API 返回内容绝不包含问题卡详细正文；
  - 请求不存在的 `problem_card_id` 明确报错而不静默忽略；
  - 任意已加载 Skill 文件内容变化必导致 `skills_version_hash` 变化。
- **验收测试标准**：
  - `uv run pytest tests/test_skills.py -v` 全绿：覆盖四层加载、渐进披露隔离校验（目录不含正文、按 ID 加载精确返回正文）、版本 Hash 稳定性与变更敏感性；
  - `ruff check/format` 全绿。

---

### T6：Harness 治理层（按 ID 隔离、120K 字节预算裁剪与白名单）
- **状态**：`DONE`
- **前置依赖**：`T2, T5`
- **参考规范**：[design.md](design.md) §4、[contracts.md](contracts.md) §3.5 & §6.2、[decisions.md](decisions.md) `ADR-005`
- **输入 / 输出**：
  - 输入：Skills 加载器、契约模型与配置阈值。
  - 输出：
    - `src/fdim/domain/harness.py`（按 `fact_ids / upstream_task_ids / problem_card_ids` 上下文隔离装配器、五段式序列化与 120,000 UTF-8 字节预算裁剪器、工具白名单守卫 `M3 / M6 / M7`、Loop 迭代与重试预算守卫）；
    - `tests/test_harness.py`。
- **关键边界**：
  - 每次调用均重建全新独立 `messages`，严禁混入未授权 `fact_ids` 或无关上游任务产物；
  - 裁剪顺序严格为 `drop_examples → deduplicate_redundancy`，绝对保留否定状态、时间归属、数值单位、矛盾证据、来源 ID 与输出 Schema；
  - 裁剪后仍超 `max_bytes` 立即抛 `CONTEXT_BUDGET_EXCEEDED`，绝不静默截断；白名单外工具立即抛 `TOOL_NOT_ALLOWED`。
- **验收测试标准**：
  - `uv run pytest tests/test_harness.py -v` 全绿：验证任务间隔离无泄漏、注入小 `max_bytes` 触发二级裁剪且受保护临床核心字段零丢失、极端超限显式抛 `CONTEXT_BUDGET_EXCEEDED`、非法工具抛 `TOOL_NOT_ALLOWED`；
  - `ruff check/format` 全绿。

---

### T7：模型与检索适配器（Mock / OpenAI-compatible 含总时长超时 / 指南切片库）
- **状态**：`DONE`
- **前置依赖**：`T2, T5`
- **参考规范**：[contracts.md](contracts.md) §7、[design.md](design.md) §2 & §5、[decisions.md](decisions.md) `ADR-003 / ADR-006`
- **输入 / 输出**：
  - 输入：`core/protocols.py` 抽象接口。
  - 输出：
    - `data/seed/guidelines/thoracic_guidelines.json`（20～30 条结构化开放胸外科指南切片，含 `EVD:{doc_id}:{chunk_id}`、适用条件与例外条款，覆盖肺结节分期、胸腺占位、多原发肺癌 vs 转移鉴别、抗凝药干扰凝血检验等场景）；
    - `src/fdim/infra/llm.py`（`DeterministicMockLLM` 支持各节点结构化响应与可编程异常/越界/成环注入；`OpenAICompatibleHTTPAdapter` 含指数退避重试、Usage 解析且缺失记 `None`、以及 `asyncio.wait_for` 请求总时长 wall-clock 超时）；
    - `src/fdim/infra/retrieval.py`（本地确定性 `LocalHashEmbedder`、`LocalLexicalReranker` 与种子指南加载器）；
    - `tests/test_infra_adapters.py`。
- **关键边界**：
  - HTTP 适配器必须通过 `asyncio.wait_for` 拦截“响应头已返回但流式保活持续挂起”的场景并抛 `MODEL_TIMEOUT`；
  - 上游未返回 `usage` 时 `prompt_tokens / completion_tokens / total_tokens` 严格为 `None`（绝不填 `0`）。
- **验收测试标准**：
  - `uv run pytest tests/test_infra_adapters.py -v` 全绿：验证 Mock LLM 确定性输出与故障注入、通过 `httpx.MockTransport` 模拟慢响应/保活挂起触发 wall-clock `MODEL_TIMEOUT`、429/5xx 有限重试、缺失 Usage 记 `None`、种子指南切片全部通过 Schema 校验；
  - `ruff check/format` 全绿。

---

### T8：M6 Agentic RAG 四阶段子图（BM25 + 向量 + RRF + 重排 + 缺口补查）
- **状态**：`DONE`
- **前置依赖**：`T6, T7`
- **参考规范**：[design.md](design.md) §3.4、[contracts.md](contracts.md) §3.3、[decisions.md](decisions.md) `ADR-006`
- **输入 / 输出**：
  - 输入：`LLMClient`、`Embedder`、`Reranker` 与种子指南切片库。
  - 输出：
    - `src/fdim/domain/m6_rag.py`（BM25 + 向量双路召回、RRF 融合、Reranker 重排 Top-5；LangGraph 四阶段子图 `Plan → Retrieve → Evaluate → Generate` 与硬退出守卫）；
    - `tests/test_m6_rag.py`。
- **关键边界**：
  - 每轮最多 **2 条**查询，最多 **3 轮**；
  - 连续两轮未新增去重有效切片强制触发 `exit_reason="no_progress"` 退出；
  - 无论何种退出，均如实返回 `evidence_chunks / evidence_ids / applicability_notes / unresolved_gaps`，绝不虚构未命中的 `evidence_id`。
- **验收测试标准**：
  - `uv run pytest tests/test_m6_rag.py -v` 全绿：验证双路召回 + RRF + 重排可命中目标指南切片；验证“药物是否干扰凝血检验”等场景首轮有缺口触发二跳改写补查并命中目标条款；验证 `sufficient`、`max_rounds`、`no_progress`、`budget_exhausted` 四类退出路径与查询上限硬约束；
  - `ruff check/format` 全绿。

---

### T9：M3 诊断分析、M5 七栏草稿与 `allowed_refs` 硬校验门禁、M7 Stub
- **状态**：`DONE`
- **前置依赖**：`T6, T8`
- **参考规范**：[design.md](design.md) §3.3、[contracts.md](contracts.md) §3.2 / §3.4 / §4、[decisions.md](decisions.md) `ADR-008`
- **输入 / 输出**：
  - 输入：Harness 装配结果、M3/M5/M7 契约与 `LLMClient`。
  - 输出：
    - `src/fdim/domain/m3.py`（M3 执行器 + 任务级可见引用硬校验 + 受控修复 1 次）；
    - `src/fdim/domain/m5.py`（M5 七栏综合器 + 全局 `allowed_refs` 构建与硬校验器 + 受控修复 1 次与发布阻断）；
    - `src/fdim/domain/m7_stub.py`（M7 预留接口 Stub）；
    - `tests/test_modules.py`。
- **关键边界**：
  - `allowed_refs` 仅包含患者真实 `source_id` 与 M6 真实命中 `evidence_id`，严禁混入问题卡目录 ID（如 `THX-PC-001`、`NCI-TET`）；
  - M5 正文栏目引用的每个 `ref_id` 必须既在 `allowed_refs` 内又出现在 `sources[]` 中；违规抛 `M5_INVALID_SOURCE_REFERENCE`，修复 1 次仍违规直接阻断，绝不返回可发布草稿；
  - M5 必须把 `absent / unknown` 资料状态与 M6 `unresolved_gaps` 映射进 `missing_information`；
  - M7 Stub 恒返回 `status="not_implemented_stub"` 且 `findings=[]`。
- **验收测试标准**：
  - `uv run pytest tests/test_modules.py -v` 全绿：覆盖 M3 正常与越界修复/阻断、M5 七栏缺栏拦截、M5 误引 `THX-PC-001` / `NCI-TET` 硬拦截（修复成功 + 修复仍失败阻断双路径）、缺失/故障资料透传至 `missing_information`、M7 Stub 契约验证；
  - `ruff check/format` 全绿。

---

### T10：4 表方言中立持久化（SQLAlchemy 2.0 Async + Alembic）与 `TraceRecorder`
- **状态**：`DONE`
- **前置依赖**：`T2`
- **参考规范**：[design.md](design.md) §7、[decisions.md](decisions.md) `ADR-007`、[proposal.md](proposal.md) §3 约束 3 & 5
- **输入 / 输出**：
  - 输入：`core/config.py` 与核心契约模型。
  - 输出：
    - `alembic.ini` 与 `alembic/`（含 4 表方言中立初始迁移脚本）；
    - `src/fdim/infra/persistence/models.py`（`AgentRunORM`、`AgentStepORM`、`AgentUsageORM`、`AgentEvaluationORM`）；
    - `src/fdim/infra/persistence/database.py`（async engine 与短事务 session factory）；
    - `src/fdim/infra/persistence/repository.py`（Run / Step / Usage / Evaluation CRUD 与分页过滤查询）；
    - `src/fdim/infra/persistence/recorder.py`（实现 `TraceRecorder` 协议的 `SQLAlchemyTraceRecorder`、`NoopTraceRecorder` 与统一凭证脱敏钩子）；
    - `tests/test_persistence.py`。
- **关键边界**：
  - ORM 列类型必须保持 SQLite / PostgreSQL 方言中立（严禁使用 PG 专属 `JSONB` 或数组类型）；
  - `agent_usage` 对每次重试独立建行（递增 `attempt_no`），缺失 Token 写入数据库 `NULL` 绝不记 `0`；
  - 脱敏钩子在写入前强制清除 `Authorization`、`token`、`api_key`、`password` 等敏感键；
  - 中断态明确支持记录 `status="interrupted"`（与断点续跑解耦）。
- **验收测试标准**：
  - `uv run pytest tests/test_persistence.py -v` 全绿：验证 Alembic `upgrade head` 在 SQLite 建表成功、4 表短事务读写、步骤父子血缘与 `skills_version_hash / validation_results` 追溯、重试独立记账且缺失 Token 存 `None`、脱敏钩子验证凭证零落盘；
  - `ruff check/format` 全绿。

---

### T11：LangGraph PER 主控状态图全链路编排与 4 表留档串联
- **状态**：`DONE`
- **前置依赖**：`T3, T4, T6, T7, T8, T9, T10`
- **参考规范**：[design.md](design.md) §1 & §3.3、[contracts.md](contracts.md) §3 & §6、[decisions.md](decisions.md) `ADR-001`
- **输入 / 输出**：
  - 输入：HIS、M1、Skills、Harness、M3、M5、M6、M7 Stub、`TraceRecorder`。
  - 输出：
    - `src/fdim/domain/orchestrator.py`（`WorkflowState`、LangGraph PER 主图：`FetchAndM1 → Plan → Execute → Receive → Replan → M5Synthesize`、DAG 无环拓扑校验器、`Replan synthesize` 硬校验闸门、事件回调总线用于对接 SSE 与 `TraceRecorder`）；
    - `tests/test_orchestrator.py`。
- **关键边界**：
  - `Plan` / `Replan` 产出成环依赖立即触发 `DEPENDENCY_CYCLE`（受控修复 1 次，仍成环阻断）；
  - `Execute` 严格按拓扑依赖串行选取首个就绪任务；
  - 每次 `Receive` 写回后必进 `Replan`；`update` 默认保留已完成有效产物；`synthesize` 若存在未完成必选任务必须由代码驳回（`REPLAN_SYNTHESIZE_REJECTED`）回退 `Execute`；
  - 任一步骤与调用尝试均经 `TraceRecorder` 落库 4 表；未通过 M5 硬校验绝不将草稿写入已发布字段。
- **验收测试标准**：
  - `uv run pytest tests/test_orchestrator.py -v` 全绿：
    1. 完整跑通全部 4 例种子病例（重点验证 `CASE-THX-002` 双病灶先完成 A/B 分灶再执行 A/B 关系综合并触发 M6 检索；`CASE-THX-003` 标 `absent`；`CASE-THX-004` 标 `unknown` 且不误报“未查”）；
    2. 覆盖 DAG 成环拦截、Replan 提前 `synthesize` 驳回、Replan `update` 保留已有产物、M5 越界引用拦截不发布且可在 4 表逆向定位出错步骤；
  - `ruff check/format` 全绿。

---

### T12：FastAPI 异步交付（`202`/SSE/`/records`）、离线评测底座与全链路验收
- **状态**：`DONE`
- **前置依赖**：`T10, T11`
- **参考规范**：[contracts.md](contracts.md) §5 & §6、[design.md](design.md) §6 & §7、[proposal.md](proposal.md) §4（医院量化验收标准映射到自动化验收）
- **输入 / 输出**：
  - 输入：PER 主控编排器、4 表仓储与配置。
  - 输出：
    - `src/fdim/api/auth.py`（认证头校验与脱敏上下文提取）；
    - `src/fdim/api/routes.py`（`POST /api/v1/diagnostic-runs (202)`、`GET /api/v1/diagnostic-runs/{run_id}`、`GET .../events` SSE、`GET /api/v1/records`、`GET /api/v1/records/{run_id}`、`GET /health`）；
    - `src/fdim/api/app.py`（FastAPI 装配与依赖注入）；
    - `src/fdim/domain/evaluation.py`（关键问题覆盖率、关键分析步骤覆盖率、重复工具调用率、Fact Macro-F1、时间混淆率、Hit@5、MRR 离线计算器，经 `TraceRecorder` 协议写入 `agent_evaluations`，零直接导入 SQLAlchemy）；
    - `tests/test_evaluation.py`、`tests/test_api_e2e.py`。
- **关键边界**：
  - `POST` 必须立即返回 HTTP `202` 并在后台协程运行；SSE 绝不推送未校验草稿正文，仅在校验落库后推送 `draft_published`；门禁未通过前 `GET` 接口 `draft` 恒为 `null`；
  - 缺认证头报 `401`，响应体与日志严禁回显原始 Token；患者范围越权报 `403`；
  - 评测计算器严格按 [proposal.md](proposal.md) §4.1 统计口径计算并落库 `agent_evaluations`。
- **验收测试标准**：
  - `uv run pytest tests/test_evaluation.py tests/test_api_e2e.py -v` 全绿：覆盖 HTTP `202` + SSE 完整事件流 + 发布后 `GET` 读七栏草稿、越界引用拦截后草稿不发布且 `/api/v1/records/{run_id}` 可逆向追溯到越界步骤、401/403 安全检查、评测指标计算与落库回查；
  - 运行全量回归 `uv run pytest`、`uv run ruff check src tests`、`uv run ruff format --check src tests` 100% 全绿。

---

### T13：轻量 Vue 3 + Vite 临床联调测试工作台与前端接入验证
- **状态**：`DONE`
- **前置依赖**：`T12`
- **参考规范**：[proposal.md](proposal.md) §2.1、[design.md](design.md) §6.1、[contracts.md](contracts.md) §5.2、[decisions.md](decisions.md) `ADR-010`
- **输入 / 输出**：
  - 输入：已完成并通过 E2E 测试的 FastAPI 后端接口。
  - 输出：
    - `src/fdim/api/routes.py` & `app.py`（补齐 `GET /api/v1/seed-cases`、本地开发 CORS 与 `frontend/dist` 静态托管）；
    - `frontend/`（Vue 3 + Vite 轻量单页工作台：病例选择、`fetch` 流式 SSE 进度时间轴、五类资料状态与原文对照、七栏草稿本地编辑复核、`/records` 只读留痕排错视图）；
    - `tests/test_api_e2e.py`（补充 `/api/v1/seed-cases` 验收断言）。
- **关键边界**：
  - SSE 必须通过 `fetch()` 请求头携带认证信息，绝不将 Token 拼入 URL；
  - 界面严禁提供任何“写回 HIS 正式诊断/医嘱”按钮，明确标注辅助参考定位；
  - 必须醒目区分 `absent`（确无资料）与 `unknown`（查询失败待核实）。
- **验收测试标准**：
  - `npm run build` 构建 Vue 3 前端零报错生成 `frontend/dist/`；
  - `uv run pytest -v`、`uv run ruff check src tests`、`uv run ruff format --check src tests` 全绿；
  - 启动 FastAPI 服务并通过浏览器实测跑通病例提交、SSE 推送、七栏对照与 `/records` 查账。

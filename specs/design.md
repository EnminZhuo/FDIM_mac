# FDIM（FM-01）系统架构与详细设计规范（Design）

> **职责边界**：本文档是 FM-01 总体架构、模块划分与职责边界、PER 主控与 M6 子 Agent 状态流转、Harness 五模块与三级记忆、四层 Skills 体系、异步发布门禁及 4 表持久化设计的唯一真实来源（Single Source of Truth）。
> 需求边界与量化验收标准见 [proposal.md](proposal.md)；精确数据契约、上游 HIS 接口文档、HTTP/SSE API 与两层错误码见 [contracts.md](contracts.md)；关键技术选型与取舍理由见 [decisions.md](decisions.md)。

---

## 1. 总体架构（集中编排层级多 Agent）

FM-01 采用**集中编排的层级多 Agent 架构**：外层由 **PER 主控 Agent（LangGraph 主状态图）**统一调度临床分析全流程，内层将规程外医学知识查证下沉给 **M6 Agentic RAG 检索子 Agent（LangGraph 四阶段子状态图）**，并由 **Harness 治理层**与**四层分层 Skills** 贯穿全链路；所有任务产物与七栏草稿经硬校验并落库至 **4 表持久化留档层**后，方经异步接口对外发布。

```mermaid
flowchart TD
    CLIENT["院内工作站 / API 调用方（patient_id + encounter_id + AuthContext）"] --> API["FastAPI 异步入口（POST 202 / SSE / GET /records）"]
    API --> HIS["上游 HIS 适配层（五类只读接口 + 三层契约检查点）"]
    HIS --> M1["M1 临床事实整理（字段粒度双路径：代码映射 + 模型抽取 + 回源校验）"]
    M1 --> STATE["State 工作记忆（患者画像 / 资料状态 / facts / sources / 任务图 / 有效产物）"]

    STATE --> PLAN["PER - Plan（问题识别 + 依赖任务图 DAG + 问题卡目录匹配）"]
    PLAN --> EXEC["PER - Execute（确定性拓扑选取就绪任务 + Harness 按需装配上下文）"]
    SKILLS["四层分层 Skills（全局 → 节点 → 科室 → 问题卡，按 ID 渐进披露）"] --> EXEC
    HARNESS["Harness 五模块（双路径检索 / 120K 三级记忆 / 隔离 / 预算与白名单 / 串行交接）"] --> EXEC

    EXEC --> M3["M3 诊断分析模块"]
    EXEC --> M6["M6 Agentic RAG 子Agent（Plan → Retrieve → Evaluate → Generate）"]
    EXEC --> M7["M7 影像分析接口（本期 Stub 预留）"]

    M3 --> RECV["PER - Receive（Schema + 引用硬校验 + 受控修复 → 写回 State）"]
    M6 --> RECV
    M7 --> RECV

    RECV --> REPLAN["PER - Replan（每次评估：continue / update / synthesize）"]
    REPLAN -->|"continue / update 剩余任务"| EXEC
    REPLAN -->|"synthesize（代码硬校验满足综合条件）"| M5["M5 报告综合（生成七栏草稿 + allowed_refs 硬校验）"]

    M5 -->|"校验通过并落库"| DB["4 表持久化留档（agent_runs / agent_steps / agent_usage / agent_evaluations）"]
    RECV --> DB
    M1 --> DB
    DB -->|"就绪事件通知"| API
```

---

## 2. 源码目录与模块职责划分（四层单向依赖架构）

目录设计同时服务于两个工程目标：**① 方便 Coding Agent 精准聚焦单任务最小上下文，避免跨层误依赖；② 方便人类开发者对照架构图 1:1 快速定位与排错回查**。

业务源码统一置于 `src/fdim/`，采用业界通用的 **Clean / 端口与适配器四层单向架构**（依赖方向严格锁定为 `api → infra & domain → core`，禁止反向或循环依赖），且 `tests/` 与 `domain/` 保持同名镜像：

```text
src/fdim/
├── core/                      # 第 1 层：内核与契约（零外部 IO，所有层可依赖）
│   ├── config.py              # 运行配置（DSN、120K 预算、超时、模型后端模式）
│   ├── errors.py              # 内部业务错误码与对外 HTTP 错误映射（契约见 contracts.md）
│   ├── protocols.py           # 抽象端口 Protocol（LLMClient / Embedder / Reranker / HISUpstreamClient / TraceRecorder）
│   └── schemas/               # Pydantic v2 统一数据契约（his.py / facts.py / workflow.py / api.py）
├── domain/                    # 第 2 层：纯业务与 Agent 编排（仅依赖 core/，不碰 FastAPI/SQLAlchemy/httpx）
│   ├── his.py                 # 上游五类 HIS 三层契约检查点与患者强绑定
│   ├── m1.py                  # M1 字段粒度双路径映射/抽取与连续原文回源校验
│   ├── skills.py              # 四层分层 Skills 加载、版本 Hash 与问题卡目录渐进披露
│   ├── harness.py             # 上下文隔离装配、120K 五段式预算裁剪、工具白名单与 Loop 守卫
│   ├── m3.py                  # M3 诊断分析模块与任务级引用校验
│   ├── m5.py                  # M5 七栏草稿综合与全局 allowed_refs 硬校验
│   ├── m6_rag.py              # M6 Agentic RAG 四阶段子图（BM25 + 向量 + RRF + 重排 + 补查）
│   ├── m7_stub.py             # M7 影像分析预留接口 Stub
│   ├── orchestrator.py        # LangGraph PER 主控状态图（Plan / Execute / Receive / Replan / M5）
│   └── evaluation.py          # 离线评测指标计算器（步骤覆盖率、冗余率、Fact F1、时间混淆率、Hit@5/MRR）
├── infra/                     # 第 3 层：基础设施与外部适配（实现 core/protocols.py，隔离一切外部 IO）
│   ├── llm.py                 # DeterministicMockLLM + OpenAICompatibleHTTPAdapter（含请求总时长超时）
│   ├── retrieval.py           # 轻量本地 Embedder / Reranker 与种子指南切片加载
│   ├── his_client.py          # SeedMockHISClient（基于种子病例模拟上游数据团队五类接口）
│   └── persistence/           # SQLAlchemy 2.0 Async 4 表 ORM、短事务仓储、TraceRecorder 与脱敏钩子
└── api/                       # 第 4 层：最外层交付入口（依赖注入装配 + HTTP/SSE 暴露）
    ├── app.py                 # FastAPI 应用装配与生命周期管理
    ├── routes.py              # 任务提交 202 / SSE 进度流 / 结果读取 / /records 只读留痕
    └── auth.py                # 院内认证上下文解析与脱敏提取
```

各核心层职责边界：
- **四层隔离原则**：更换数据库（SQLite → PostgreSQL）、切换大模型（Mock → 院内私有 DeepSeek/Qwen）、替换真实上游 HIS 服务，改动全部收敛在 `infra/` 层，`domain/` 核心业务代码零修改。
- **确定性代码 vs 大模型边界**：患者归属绑定、三层 HIS 状态判定、结构化字段直映、DAG 无环检查、就绪任务选择、上下文裁剪、`allowed_refs` 白名单校验、退出条件与落库发布门禁**全部由确定性代码强制执行**；大模型仅承担自由文本语义抽取（M1 文本路径）、问题与计划生成（Plan）、诊断推理（M3）、检索改写与证据评估（M6）、重规划判断（Replan）与草稿综合（M5）。

---

## 3. 核心业务链路与模块详细设计

### 3.1 上游五类 HIS 资料获取与三层契约检查点（`domain/his.py`）
面对存量 HIS 弱 SLA 与“禁直连、仅读接口”约束，拉取五类资料（基本资料、当前住院信息、结构化临床数据、病历文书、**入院前最近一次门诊资料**）时逐类通过三层检查点：
1. **第一层：传输层检查**：校验网络连通、总时长超时与 HTTP 状态码（处理超时、断网、429、5xx、401/403）。权限不足立即终止并报权限错误；传输故障允许有限次退避重试，重试耗尽后该类资料标为 `data_status="unknown"`。
2. **第二层：业务状态与 Schema 校验**：HTTP 200 仍可能业务失败；使用 Pydantic 校验上游返回信封与业务 `query_status`。若 `query_status != "completed"` 或 Schema 非法，直接标记 `data_status="unknown"` 并记录具体错误码。
3. **第三层：数据存在性判定**：**仅当** HTTP 成功 + `query_status == "completed"` + Schema 合法 + `records == []` 时，才标记 `data_status="absent"`；非空记录标记 `data_status="present"`。
4. **患者强隔离绑定**：后端代码校验返回体中的 `patient_id`（以及第 2/3/4 类的 `encounter_id`）与本次授权请求完全一致，不一致直接判越权阻断；为每条原始记录生成确定性 `source_id` 并强绑定归属，绝不交给下游模型编造。

### 3.2 M1 临床事实整理（`domain/m1.py`）
围绕“减负、统一、溯源”目标，M1 采用**按字段粒度的双路径分流**（而非按整份文档一刀切）：
1. **代码直接映射路径（零 LLM 消耗）**：患者基本画像、住院基础信息、结构化检验数值与单位、生命体征、既有诊断编码、医嘱与门诊处方等明确结构化字段，直接由确定性代码映射为统一 10 类 `Literal` Fact，天然 100% 保留数值、单位、参考区间与来源 ID。
2. **模型语义抽取路径（自由文本）**：病历文书正文、影像/检查文字报告所见与印象、门诊病程自由文本等，按文档片段调用 M1 抽取模型协议输出紧凑候选事实，再由后端代码补齐患者/批次绑定与展开为完整 Fact 契约。
3. **双时间归属分离**：严格区分 `event_time`（临床事件实际发生时间，如既往手术/外院 CT 时间）与 `recorded_at`（院内系统记录/报告出具时间），并显式标注 `temporality`（`current / historical / unknown`）与 `assertion`（`positive / negative / suspected / unknown`）。
4. **连续原文回源硬校验**：对模型抽取路径输出的每条 `quote`，确定性代码校验其必须为绑定 `source_id` 对应原文中的**连续子串**（允许规范化首尾空白，严禁跨句拼接或改写，例如原文“无胸闷、胸痛、呼吸困难”被改写为“无胸痛”将被立即拦截）。校验失败先触发带错因的受控修复一次；仍失败则剔除违规候选并将该段文本记入异常告警与待核实范围，绝不放行篡改引用。

### 3.3 PER 主控编排与状态流转（`domain/orchestrator.py`）
采用 LangGraph 构建外层 PER 主状态图，工作记忆 `WorkflowState` 保存本次运行的患者画像、五类资料状态、统一 `facts`、`sources`、`problem_set`、`plan_tasks`（含 `plan_revision`）、`task_outputs`（有效产物）、`allowed_refs`、预算计数与校验历史。

```mermaid
stateDiagram-v2
    [*] --> FetchAndM1: 授权请求进入
    FetchAndM1 --> Plan: 写入 facts / sources / data_status
    Plan --> Execute: DAG 无环校验通过
    Plan --> Failed: 依赖成环或连续非法
    Execute --> RunM3: tool = M3
    Execute --> RunM6: tool = M6
    Execute --> RunM7: tool = M7 (Stub)
    RunM3 --> Receive
    RunM6 --> Receive
    RunM7 --> Receive
    Receive --> Replan: 硬校验通过并写回有效产物
    Receive --> Blocked: 致命错误或修复仍失败
    Replan --> Execute: decision = continue / update
    Replan --> M5Synthesize: decision = synthesize 且代码硬校验通过
    M5Synthesize --> Published: 七栏 Schema + allowed_refs 通过并落库
    M5Synthesize --> Blocked: 修复一次后仍违规
    Published --> [*]
    Blocked --> [*]
    Failed --> [*]
```

关键节点职责与硬规则：
1. **Plan（合并原 M2 问题识别）**：输入患者画像、关键事实摘要、五类资料 `data_status`（如实告知 `absent` / `unknown`）及**胸外科问题卡目录索引**（仅目录，不注入正文），一次输出 `problem_set`（临床问题集）与 `plan_tasks`（显式声明 `task_id`、`problem_id`、`tool_type`、`depends_on`、`problem_card_ids`、`fact_ids`）。后端代码执行**拓扑无环校验（DAG 检测）**与工具白名单校验；若成环直接抛出 `DEPENDENCY_CYCLE` 并在受控修复一次失败后阻断。
2. **Execute（确定性调度）**：不由 LLM 临场猜下一步，由确定性代码从 `plan_tasks` 中按拓扑顺序选取首个 `status == "pending"` 且所有 `depends_on` 均已有有效产物的就绪任务；调用 Harness 按 `fact_ids / upstream_task_ids / problem_card_ids` 装配独立隔离上下文，再分发至 `M3 / M6 / M7(Stub)`。
3. **Receive（校验闸门）**：对模块返回执行两道硬校验：① Pydantic Schema 校验；② 来源引用白名单校验（M3 输出引用必须落在其可见的 `fact_ids`、上游有效产物及 M6 证据范围内；M6 证据 ID 由后端注册入 `allowed_refs`）。校验失败允许**带具体错因触发受控修复一次**；通过后更新任务状态为 `completed` 并写回 `State` 有效产物，同时落库 `agent_steps`。
4. **Replan（动态评估）**：**每次 Receive 成功后均进入 Replan**，依据最新有效产物、剩余未执行任务、新暴露的证据缺口与预算余量输出三种决策：
   - `continue`：保持剩余任务不变，返回 Execute；
   - `update`：修订剩余未完成任务列表（新增补查任务、调整依赖或取消冗余任务），`plan_revision += 1`，**默认保留所有已完成任务的有效产物，禁止无故作废已验证结论**，且新计划须再次通过 DAG 无环校验；
   - `synthesize`：申请进入 M5 综合阶段。**后端代码必须对 `synthesize` 做硬校验**：确认无未完成的必选任务（或仅剩因预算/不可用资料而显式降级标记的任务），否则强制驳回回退至 Execute 或按预算退出规则处理。
5. **M5 报告综合与发布门禁**：仅在满足综合条件后进入，输入患者画像、关键事实、全部有效任务产物、五类资料 `data_status`（显式带出 `absent` / `unknown`）与本次 `allowed_refs` 白名单，生成七栏诊断草稿。草稿须通过：① 七栏完整 Pydantic Schema 校验；② **全局 `allowed_refs` 硬校验**（任何不在患者真实 `source_id` 或 M6 真实检索证据 ID 集合内的引用——例如误把问题卡目录 ID 如 `THX-PC-001` 当证据来源——立即抛出 `M5_INVALID_SOURCE_REFERENCE` 拦截）。失败仅允许带错因修复一次，仍失败则阻断发布并落库失败状态，绝不流出未校验草稿。

### 3.4 M6 Agentic RAG 检索子 Agent（`domain/m6_rag.py`）
M6 作为独立 LangGraph 四阶段子图运行，解决“文档找对了但问题没答全”的多跳医学取证需求：
1. **Plan（查询规划 / 缺口改写）**：首轮将 M3/PER 提出的临床取证问题拆解为最多 **2 条**结构化检索查询（含科室/适用条件元数据过滤条件）；后续轮次仅围绕上一轮 Evaluate 暴露的具体证据缺口生成补充改写查询。
2. **Retrieve（双路混合召回 + 融合 + 重排）**：
   - 稀疏路径：BM25 关键词检索（覆盖医学专名、分期、药物名与检验项），召回 Top-K（设计配额 Top-50，种子库不足时取全量）；
   - 稠密路径：Embedder 向量相似度检索，召回 Top-K（设计配额 Top-50）；
   - 融合与重排：通过 **RRF（Reciprocal Rank Fusion）** 合并去重后取候选池（上限 40 条），交由 Reranker 协议精排输出本轮最终 **Top-5** 证据切片，并与历史轮次去重合并。
3. **Evaluate（证据充分性评估与缺口识别）**：结合当前患者适用条件与例外条款，判断已召回切片是否足以回答原问题；若不足，输出结构化 `evidence_gaps` 决定继续补查。
4. **硬退出条件（代码强制守卫）**：
   - 证据充分（`sufficient == True`）→ 进入 Generate；
   - 达到最大轮次上限（**3 轮**，每轮最多 **2 条查询**）→ 强制进入 Generate；
   - **无进展退出**：连续两轮未新增任何去重后有效证据切片，或缺口列表无实质收敛 → 强制进入 Generate；
   - Token/调用预算耗尽 → 强制进入 Generate。
5. **Generate（带引用知识回答）**：汇总已命中的真实切片，输出带切片 `evidence_id` 引用、适用条件说明、注意事项及**未解缺口（`unresolved_gaps`）**的结构化结果交回 Receive；真实命中的切片 `evidence_id` 由后端注册入全局 `allowed_refs`。

---

## 4. Harness 五大模块与三级记忆设计

Harness 贯穿整个运行期，将临床安全红线和工程鲁棒性固化为代码级不变量：

| Harness 模块 | 核心机制与不变量 |
| :--- | :--- |
| **1. 信息检索双路径** | ① **规程知识**走确定性路径：Plan 仅见问题卡目录索引，Execute 按 `problem_card_ids` 精确加载正文（渐进式披露，避免一次性塞入全部科室规程）；② **规程外医学文献/指南**走 M6 Agentic RAG 子循环。 |
| **2. 上下文与三级记忆** | - **瞬时记忆（单次上下文）**：统一五段式结构（`指令 → 问题与患者正文 → 规程正文 → 输出 Schema 要求 → 样例`），受 **120,000 UTF-8 字节**预算硬保护。<br>- **工作记忆（`State`）**：保存本次运行全量资料、Fact、来源、任务 DAG 与有效产物，跨节点共享但不整体塞入单次 Prompt。<br>- **长期/程序性记忆（分层 Skills）**：文件系统版本化维护（计算 SHA-256 内容 Hash 写入 `agent_steps` 供追溯），**不跨次存储/召回患者历史结论**。 |
| **3. 上下文隔离** | 完整资料驻留在模型外的 `State` 中；每次调用前由 Harness 代码按当前任务绑定的 `fact_ids / upstream_task_ids / problem_card_ids` 精确取数，并**每次重建独立 `messages`**，防止跨任务串味与历史无效尝试污染当前推理。 |
| **4. Loop 与指令约束** | 工具白名单仅允许 `M3 / M6 / M7(stub)`，彻底禁用 Shell、文件系统写入或 HIS 写回；强约束最大 PER 迭代步数、单任务重试次数（传输重试 ≤ 2 次，Schema/引用修复 ≤ 1 次）、M6 轮次（≤ 3 轮）及 HTTP **请求总时长超时（wall-clock timeout）**。 |
| **5. 通信与并发控制** | 本期在 PER Execute 节点对就绪任务执行**按拓扑依赖串行调度**，任务间仅通过经 Receive 硬校验后的 `State` 结构化产物交接，既避免院内单卡推理并发过载，又消除并行分支的状态合并竞争。 |

### 4.1 120K 五段式上下文预算保护与确定性裁剪策略
每次构造模型调用输入前，Harness 计算序列化后五段上下文的总 UTF-8 字节数（上限 `MAX_CONTEXT_BYTES = 120_000`，默认预留输出缓冲配额，单测允许通过配置注入较小阈值以验证裁剪与阻断逻辑）：
1. **受保护不可裁剪核心（绝对底线）**：指令核心、临床否定状态（`assertion="negative"`）、时间归属（`event_time / recorded_at / temporality`）、检验数值与单位、矛盾证据、来源引用 ID（`source_id / evidence_id`）及输出 Schema 约束。
2. **确定性降级裁剪顺序（仅在超限时依次触发）**：
   - **Step 1**：移除全部非必要样例段（Few-shot examples）；
   - **Step 2**：去重与精简病历正文/上游说明中的模板重复段落与低优先级非核心辅助背景（严格保留上述受保护核心字段）；
   - **Step 3**：若仍超过预算上限，**绝不静默截断**，直接抛出 `CONTEXT_BUDGET_EXCEEDED`（供上层拆任务或显式报错阻断），并在 `agent_steps` 中记录裁剪明细与预算超限审计信息。

---

## 5. 四层分层 Skills 体系与精简高覆盖种子资产

Skills 资产以声明式文件存放于 `skills/` 目录，启动时加载并计算版本 Hash（写入每步留痕）：
1. **Layer 1 全局层（`skills/global/`）**：全平台医疗安全红线、禁止自动写回、忠实原文与缺失/故障区分通则。
2. **Layer 2 节点层（`skills/node/`）**：`m1_extract`、`per_plan`、`m3_analyze`、`per_replan`、`m5_synthesize`、`m6_rag` 各节点专用角色指令与输出纪律。
3. **Layer 3 科室层（`skills/department/thoracic_surgery/`）**：胸外科住院诊疗通用关注点、跨时域影像/检验对比规范、病历质控口径要求。
4. **Layer 4 问题卡层（`skills/department/thoracic_surgery/problem_cards/`）**：
   - 包含一份轻量目录索引（`catalog.json` / 自动聚合元数据，含 `card_id / title / trigger_conditions / required_data`），供 **Plan 阶段**快速画像匹配；
   - 包含 **4～5 张精简高覆盖胸外科问题卡正文**，供 **Execute 阶段**按 `problem_card_ids` 渐进式披露，至少覆盖：
     1. `THX-PC-001`：肺部单一病灶/结节性质与分期评估；
     2. `THX-PC-002`：胸腺/纵隔占位评估（含病理与影像对比及指南检索触发条件）；
     3. `THX-PC-003`：多病灶关系综合评估（**显式依赖子病灶各自有效分析产物，用于验证双病灶 DAG 调度**）；
     4. `THX-PC-004`：术前基础合并症与关键检验/门诊跨时域异常评估；
     5. `THX-PC-005`：缺失资料与接口异常场景下的保守鉴别与待补充项核查。

精简高覆盖种子数据置于 `data/seed/`：
- **4 例合成胸外科病例**（模拟上游 HIS 五类返回）：
  1. `CASE-THX-001`：标准单病灶病例（含最近一次门诊与本次住院跨时域指标变化 + 否定表述回源验证）；
  2. `CASE-THX-002`：**双病灶前置依赖病例**（病灶 A 有病理结论、病灶 B 仅影像描述，触发 Plan 生成 `A → B → A/B 关系综合` 依赖 DAG 及 M6 指南查证）；
  3. `CASE-THX-003`：部分资料确无病例（如入院前无门诊记录，HTTP 200 + `completed` + `records=[]` → 正确标 `absent`）；
  4. `CASE-THX-004`：部分上游接口故障病例（如结构化检验接口超时或返回业务失败 → 正确标 `unknown` 且绝不误报“未查”）。
- **开放胸外科指南种子切片库**（约 20～30 条结构化切片，涵盖肺结节分期、胸腺上皮肿瘤、多原发肺癌 vs 转移鉴别、抗凝/检验干扰注意事项等），用于离线端到端验证 BM25 + 向量 + RRF + 重排 + M6 多跳补查。

---

## 6. 异步服务交付、发布门禁与两层异常处理

### 6.1 异步提交、SSE 推送与轻量 Vue 3 联调工作台
1. 调用方发起分析请求 → FastAPI 解析并脱敏鉴权上下文、校验基础入参、创建 `agent_runs` 初始记录（`status="queued"`）→ 立即返回 HTTP `202 Accepted`（含 `run_id` 与状态查询/SSE 链接），后台异步协程启动 PER 编排。
2. SSE 接口持续向调用方推送细粒度进度事件（如 `his_fetched`、`m1_completed`、`plan_created`、`task_started`、`task_completed`、`replan_decided`、`draft_published`、`run_failed`）。
3. **严格发布门禁**：M5 生成的七栏草稿**绝不逐 Token 流式直出**；必须先完成 Schema 校验 + `allowed_refs` 硬校验 + 写入 `agent_runs` 成功落库后，才推送 `draft_published` 就绪事件，调用方再通过只读详情接口获取已校验草稿。
4. **轻量 Vue 3 联调工作台（`frontend/`）**：基于 Vue 3 + Vite 实现单页联调界面，通过 `fetch()` 流式读取 SSE（保留标准 `Authorization` / `X-Actor-Id` 请求头，绝不将 Token 放入 URL 参数），支持种子病例一键提交、五类资料状态与原文对照、七栏草稿本地编辑复核（无写回按钮）与 `/records` 留痕排错回查；构建产物 `frontend/dist/` 可直接由 FastAPI 托管同源访问。

### 6.2 两层异常处理策略
对外统一响应信封与对内精确业务错误码的定义见 [contracts.md](contracts.md)，运行期恢复策略严格分层：
- **有限重试**：上游 HIS 传输抖动 / 模型 HTTP 传输超时或 429/5xx → 指数退避有限重试（每次重试在 `agent_usage` 中独立记账）。
- **受控带错因修复一次**：M1 非连续原文引用、Plan/Replan JSON 或 DAG 非法、M3/M5 Schema 或引用越界 → 将明确错因反馈模型尝试修复 **1 次**；修复后仍不合法则立即阻断，绝不带病流转。
- **立即阻断**：越权访问、患者 ID 归属不匹配、裁剪后仍超 120K 上下文预算（`CONTEXT_BUDGET_EXCEEDED`）、修复后仍存在依赖成环或引用越界 → 任务记为 `failed` 并落库错误码与溯源信息。
- **可控降级**：非关键可选资料标为 `unknown / absent` 时继续执行，但将对应资料状态强制透传至 Plan / M3 / M5，在七栏草稿 `missing_information` 中显式提示医生核实。

---

## 7. 4 表持久化留档与逆向排错设计（`infra/persistence/`）

持久化层基于 SQLAlchemy 2.0 Async + Alembic，采用**方言中立 Schema**（默认 SQLite `aiosqlite` 本地零依赖启动，切 DSN 即可无缝对接 PostgreSQL `asyncpg`），通过**短事务**由 `TraceRecorder` 写入以下四张核心表：

| 表名 | 粒度 | 核心字段与职责（精确列定义随迁移与契约对齐） |
| :--- | :--- | :--- |
| **`agent_runs`** | 任务级 | `run_id`、`patient_id`、`encounter_id`、脱敏后 `actor_id/department`、`status`（`queued / running / completed / failed / interrupted`）、五类 HIS 资料快照与 `data_status` 汇总、最终校验通过的七栏草稿、错误码/摘要、起止时间戳。 |
| **`agent_steps`** | 步骤级 | `step_execution_id`、`run_id`、`parent_step_id`、`node_name`、`task_id`、`plan_revision`、`input_refs`（引用的 `fact_ids / source_ids / upstream_task_ids`）、脱敏输入/输出载荷、所用 Skills/模型版本 Hash、`validation_results`（Schema 与 `allowed_refs` 校验明细）、耗时与状态。 |
| **`agent_usage`** | 逐次模型调用级 | `usage_id`、`run_id`、`step_execution_id`、`attempt_no`（**每次重试独立建行记账**）、`provider / model_name`、`prompt_tokens`、`completion_tokens`、`total_tokens`（**上游未返回时严格记 `null`，绝不记 `0`**）、`latency_ms`、计费依据与状态。 |
| **`agent_evaluations`** | 评测级 | `eval_id`、`dataset_name`、`run_id`（可空，支持模块离线批量评测）、评测类型（`e2e / m1 / m6 / per`）、`tp / fp / fn` 样本明细、汇总指标 JSON（步骤覆盖率、冗余率、Fact F1、时间混淆率、Hit@5、MRR）与时间戳。 |

关键设计边界：
1. **逆向排错链路**：出现错稿或越界拦截时，通过 `/api/v1/records/{run_id}` 沿 `agent_runs（草稿/报错） → agent_steps（validation_results & 实际装配输入 & Skills 版本 Hash） → parent_step_id（上游 M3/M6/M1 步骤） → 原始五类快照原文` 精准定位首次偏离点。
2. **统一脱敏钩子**：`TraceRecorder` 与全局日志中间件在落库/输出前统一剥离 `Authorization`、`X-API-Key`、`token` 等敏感字段，确保凭证零落盘。
3. **留档 ≠ 断点续跑**：进程异常中断时仅标记 `status="interrupted"`，保留已完成步骤供审计排错；中段状态恢复属于 Phase 2（LangGraph Checkpointer + 幂等去重）。

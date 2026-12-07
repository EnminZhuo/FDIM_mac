# AGENTS.md — FDIM（FM-01）SDD 工程入口与工作流纪律

> **项目定位**：FDIM 院内临床诊断辅助模块（FM-01，首期验证场景为胸外科住院诊疗）的标准 SDD（Spec-Driven Development）从零重构工程。
> **当前阶段约束**：严格遵循「立规范 → 拆任务 → 写代码 → 跑测试与调试 → 变更自顶向下维护」闭环。

---

## 1. 规范文档索引（Single Source of Truth）

每类信息只在一份文档中权威定义，禁止跨文档复制粘贴导致漂移：

| 文档路径 | 职责边界（唯一真实来源） | 维护原则 |
| :--- | :--- | :--- |
| [AGENTS.md](AGENTS.md) | 长期记忆入口、规范索引、不可逾越红线、SDD 工作流纪律与常用命令 | 随顶层结构变化同步更新 |
| [specs/proposal.md](specs/proposal.md) | 项目背景与目标、In-Scope / Out-of-Scope、技术约束、总体验收标准、统一术语表 | 需求变更先改此处，冲突旧表述直接覆盖 |
| [specs/design.md](specs/design.md) | 总体架构（PER 主控 + M6 子 Agent + Harness 五模块/三级记忆 + 四层 Skills + 4 表留档）、模块职责边界与状态流转 | 架构与模块边界唯一来源，直接覆盖旧设计 |
| [specs/contracts.md](specs/contracts.md) | 跨模块数据契约与接口规范（五类 HIS 三层状态、10 类 `Literal` Fact、七栏草稿、工具/子 Agent I/O、HTTP/SSE API、两层错误码） | 字段名、枚举值、错误码、校验规则唯一来源 |
| [specs/decisions.md](specs/decisions.md) | 关键技术选型与架构取舍记录（ADR） | **仅追加（Append-Only）**，保留演进决策与取舍理由 |
| [specs/tasks.md](specs/tasks.md) | 按依赖顺序拆解的原子任务（`T1, T2, ...`）、输入/输出、关键边界、验收测试标准与状态（`TODO / IN_PROGRESS / DONE`） | 每次仅推进单个任务，测试全绿后标为 `DONE` |

---

## 2. 目标目录结构约定

```text
fdim_sdd/
├── AGENTS.md                 # 本文件：全局索引与工程纪律
├── pyproject.toml            # uv / Python 项目配置、依赖、pytest 与 ruff 规则
├── specs/                    # SDD 规范文档（需求、设计、契约、ADR、任务）
├── skills/                   # 分层 Skills 资产（global / node / department / problem_cards）
├── data/seed/                # 精简高覆盖合成种子资产（模拟 HIS 病例 + 开放胸外科指南切片）
├── alembic/                  # 数据库 Schema 迁移脚本（SQLite / PostgreSQL 通用）
├── frontend/                 # 轻量 Vue 3 + Vite 临床联调测试工作台
├── src/fdim/                 # 业务源码
└── tests/                    # pytest 单元测试、契约校验测试与端到端验收测试
```

---

## 3. SDD 核心工作流纪律

1. **颗粒度原则（恰好够执行）**
   - 功能边界、模块职责、接口契约、错误边界、预算/退出条件和验收标准必须写死在 `specs/` 中，不留给编码阶段猜测。
   - 函数内部局部实现细节不写死在规范中，保持代码层的实现弹性。
2. **变更自顶向下原则**
   - 编码或调试中发现规范疏漏、需求调整或契约缺陷时，先定位受影响的最上游层级：
     `specs/proposal.md` → `specs/design.md` & `specs/contracts.md` → `specs/tasks.md` → `src/` → `tests/`
   - 从受影响层开始自顶向下同步修改；冲突的旧规范直接删除覆盖（历史由 Git 留痕），重大选型变更在 `specs/decisions.md` 追加一条新 ADR。
3. **跨文档一致性检查（Analyze）**
   - 每次新增或修改 `specs/` 下任何文档后，主动检查文档间是否存在术语、字段名、枚举值、错误码、范围边界或任务依赖冲突。
4. **单任务闭环与上下文克制**
   - 进入编码阶段后，**每次只执行用户明确指定的单个任务**（例如只做 `T1`，绝不顺手做 `T2`）。
   - 执行单任务时只召回三类上下文：① 全局约束（本文件 + 相关红线）；② 当前任务定义与对应契约（`tasks.md` + `contracts.md` / `design.md` 对应章节）；③ 前置已完成的相关代码。
   - 执行节奏：**先写/对齐 pytest 验收测试 → 编写最小实现 → 运行 `pytest` 与 `ruff` 全绿 → 将 `tasks.md` 对应项更新为 `DONE` → 提示用户执行 Git 提交**。

---

## 4. 不可逾越的领域安全与工程红线

任何架构调整与代码实现都必须无条件满足以下红线：

1. **严格的数据范围与患者隔离**
   - 单次运行仅限已授权的 `patient_id + encounter_id` 所对应的五类 HIS 资料；第 5 类资料明确为**本次住院前最近一次门诊资料**（绝非上次住院记录）。
   - 患者归属、住院批次、来源 ID 全部由后端代码强绑定，**绝不允许向量检索或 LLM 输出决定患者归属**。
   - 任何日志、留档表或错误响应中严禁记录原始凭证、Token 或未脱敏认证头。
2. **严分“确无资料”与“查询失败”**
   - 仅当 HTTP 成功 + 上游业务状态 `completed` + 返回记录为空时，才标记 `data_status="absent"`；任何传输故障、业务失败或 Schema 违规一律标记 `data_status="unknown"`，严禁向下游误报“未做过某检查/无病史”。
3. **临床安全与发布前硬校验**
   - 七栏诊断草稿定位为**临床辅助参考**，绝不提供自动写回正式诊断或医嘱的能力。
   - 草稿与任务产物必须通过 Pydantic Schema 校验与 `allowed_refs` 来源引用硬校验并完成落库，方可向调用方/SSE 发布，绝不流式直出未校验草稿。
4. **上下文预算保护不静默截断**
   - 单次模型调用上下文遵循五段式结构与 120K 预算保护；超限时按既定优先级裁剪非必要样例与冗余重复，**严禁丢失否定状态、时间归属、数值单位、矛盾信息、来源引用及输出 Schema**；仍超限则报错或拆任务，绝不静默截断。
5. **留档与续跑边界清晰**
   - 4 表持久化（`agent_runs / agent_steps / agent_usage / agent_evaluations`）服务于排错、追溯、成本记账与质量评测；重试必须独立记账，缺失 Token 记 `null` 不记 `0`。4 表留档**不等同于** LangGraph Checkpointer 断点续跑。

---

## 5. 常用开发与验证命令（`T1` 初始化后可用）

```bash
# 同步依赖
uv sync --dev

# 运行全量测试
uv run pytest

# 运行单任务验收测试示例
uv run pytest tests/test_xxx.py -v

# 代码规范检查与格式化
uv run ruff check src tests
uv run ruff format --check src tests
```

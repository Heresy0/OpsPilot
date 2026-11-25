# IT Incident Agent

**智能 IT 故障辅助诊断与受控修复系统**

从故障工单出发，让模型在授权范围和调用预算内自主查询日志、指标、变更与运维知识，形成带来源引用、经过语义审阅的诊断报告，交由人工核查。项目同时实现独立的修复提案、审批、执行与恢复验证模块，受报告准入规则约束。

技术栈：**Python · LangGraph · Pydantic · FastAPI · PostgreSQL / pgvector · Vue 3**

[工作流程](#工作流程) · [核心设计](#核心设计) · [评估结果](#评估结果) · [快速体验](#快速体验) · [本地完整运行](#本地完整运行) · [文档导航](#文档导航)

## 项目解决什么问题

故障排查往往需要在日志、指标、变更记录和排障手册之间反复查找信息。直接让模型给出结论，还会遇到依据难以核对、重复查询、结构化输出失败和修复操作难以约束等问题。

本项目把取证、诊断、审阅和修复衔接起来：模型决定下一步查什么、如何解释证据，程序负责工具执行、权限、预算、引用校验和运行状态。最终报告保留诊断依据、信息缺口与人工核查建议，供使用者继续判断和处理。

前端支持创建工单、通过 SSE 查看运行事件、回读报告，以及在报告后追加信息并发起关联诊断。当前默认 v2 流程以报告交付和人工核查为终点，v2 报告尚未开放修复执行准入；修复模块的能力与限制见下文。

## 工作流程

```mermaid
flowchart TD
    Ticket[工单接入与范围绑定] --> Collect[调查角色自主选择取证动作]
    Collect --> Tools[程序校验并执行只读工具]
    Tools --> Evidence[证据快照与查询台账]
    Evidence --> Collect
    Collect --> Diagnose[诊断角色形成带引用的结论与建议]
    Diagnose --> Review[审阅角色逐项核对证据支持]
    Review --> Decision{按条件质疑并判断是否返工}
    Decision -->|有异议且预算允许| Rework[补查或修订，最多一轮]
    Rework --> ReReview[绑定新版本重新审阅]
    ReReview --> Report[保存并交付报告与信息缺口]
    Decision -->|结束或交接| Report
    Report --> Human[人工核查与确认处理结果]
    Eligible[符合修复准入条件的报告] --> Approval[人工提出修复方案并审批]
    Approval --> Execute[显式执行已登记动作]
    Execute --> Verify[恢复验证与结果记录]
```

当前 v2 由 LangGraph 编排取证、诊断、审阅、质疑、返工、发布和收尾七个阶段。四个模型角色可以共用同一个底层模型，质疑按条件触发：

| 角色 | 职责 |
| --- | --- |
| 调查 `investigation` | 根据工单和已返回结果，逐步选择合法查询或结束取证 |
| 诊断 `diagnosis` | 基于已取得的证据提出有限结论和人工核查建议 |
| 审阅 `reviewer` | 逐项判断结论是否受证据支持、核查建议是否适当 |
| 质疑 `challenger` | 检查已获支持的结论是否忽略反例、来源限制或因果缺口 |

## 核心设计

### 自主取证与可追溯证据

封装指标、日志、近期变更、历史工单、排障手册和服务负责人六类只读工具。真实服务通过登记配置接入 Prometheus、Loki 等观测源，模型根据可用能力选择取证路径，程序校验参数、身份及服务、环境和时间范围。

证据保存来源、时间、数据版本和内容哈希，并提供字段级引用，便于核对报告中的判断。排障手册支持切分、向量化及 pgvector 检索，按租户、服务、环境和版本限定范围；手册与历史事故作为排查线索，与当前故障观测分别记录。

### 模型决策与运行控制分离

v2 针对重复取证、复杂结构化输出中断等问题，将运行控制集中到程序侧（Harness）：

- **统一预算**：管理模型调用、工具调用、输入长度和时间，预留诊断与交付所需额度。
- **查询去重**：记录已执行查询及查空、失败、截断等状态，约束重复取证并保留覆盖缺口。
- **局部格式纠正**：用 Pydantic 校验输出契约，针对失败条目进行有限纠正。
- **版本绑定审阅**：审阅结果绑定结论和证据版本；内容更新后重新审阅。
- **单轮语义返工**：根据当前异议补查或修订，共用原有总预算，最多一轮。

### 检查点与可靠恢复

接入 PostgreSQL 图检查点、阶段快照和调用账本。中断恢复沿用原运行 ID、截止时间、已用预算、证据及审阅版本和返工次数；通过预算预扣、已保存响应回执复用与执行代次校验，约束重复调用和旧执行者写入。

报告与终态事件原子提交，重复交付保持幂等。外部调用结果未知时，保留预算扣减并停止自动重发，交由人工核查。检查点恢复默认关闭，通过 `INCIDENT_CHECKPOINT_MODE=postgres_v1` 为新运行显式开启；当前支持单后端进程。详见[检查点与恢复边界](examples/checkpoint-recovery.md)。

### 人工审批与受控修复

独立修复模块实现了从符合准入条件的报告到人工提案、审批、显式执行与恢复验证的链路。修复方案绑定报告来源、工单修订和服务配置，通过事务认领防止重复执行，未知回执转人工处理。不完整报告及含未核验用户记录的报告不获得修复准入。

动作和目标由服务端预先登记，执行后验证恢复情况。诊断阶段的工具保持只读，工单解决状态由具备权限的人工确认。

**当前可用范围**：默认 `autonomous_v2` 报告被[修复准入检查](app/repairs/service.py)明确拒绝（`REPAIR_ENGINE_NOT_ELIGIBLE`）。因此，上述修复模块能力与当前 v2 诊断交付分别说明；不能把 v2 报告生成成功解释为已可执行修复。

### 分层评估与可观测性

记录阶段事件、调用轨迹、证据引用、Token 用量与预算消耗，并通过 HTTP / SSE 交付运行状态。评估覆盖版本冻结对照、模型角色替换、预算实验、数据库故障注入及前端交付；GitHub Actions 执行后端回归、前端构建和 PostgreSQL / pgvector 集成测试。

## 评估结果

以下结果来自已保存的冻结实验，分别回答运行可靠性和诊断质量问题。

### v2 重构：22 组配对验收

旧版与 v2 使用相同的 `qwen3.7-flash` 模型配置、相同案例和预算，每次最多 **12 次模型调用、8 次工具调用、180 秒**，每版各运行 22 次。

| 指标 | 旧版 | v2 |
| --- | --- | --- |
| 最终结构／引用／审阅契约中断 | 8/22 | 0/22 |
| 端到端平均运行耗时 | 约 52.1 秒 | 约 28.7 秒，降低约 45% |

这组配对包含开发案例、相关变体和重复运行，说明该实验中的工程可靠性与耗时变化。原始口径见[冻结版本配对验收](evals/frozen-version-validation-20261018.json)。

### 跨案例诊断：8 类合成故障，各重复 3 次

端到端评测使用 `qwen3.7-flash`，每次最多 **16 次模型调用、8 次工具调用、180 秒**，共 24 次运行。

| 指标 | 结果 |
| --- | --- |
| 关键证据取得 | 24/24 |
| 根因内容正确 | 21/24（87.5%） |
| 因果链正确 | 22/24（91.7%） |

这里的 24 次运行来自 8 个构造案例的重复评测，判定采用**非盲 AI 裁决**，尚无人工金标或生产准确率。关键证据取得表示原始记录进入存储；流程 `completed`、内部审阅 `passed` 与根因正确分别统计。预置充分证据阶段另行评分，未混入上表。详见[跨案例评分](evals/rca-cross-case-scorecard-20261018.json)、[实验设计与复现](evals/rca-cross-case-validation-20261018.json)及[评估阅读指南](examples/evaluation-guide.md)。

## 快速体验

先用免费 CLI 了解完整诊断流程。需要 **Python 3.12**；以下为 Windows PowerShell 命令，已有仓库和虚拟环境可跳过对应准备步骤。

```powershell
git clone https://github.com/Heresy0/IT_Incident_Agent.git
cd IT_Incident_Agent
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:PYTHONIOENCODING='utf-8'
.\.venv\Scripts\python.exe main.py --fake --case case_001 --output output/v2-demo
```

`--fake` 使用脚本模型和合成观测，运行实际 v2 取证、审阅及有界返工链路，无需模型 Key、数据库或 Docker。终端显示报告，`output/v2-demo/` 保存以运行 ID 命名的 JSON 和 Markdown 文件。这用于体验与验证流程，模型质量按上面的独立实验解释。

还可离线检查观测数据：

```powershell
$env:PYTHONPATH='app'
.\.venv\Scripts\python.exe -m evals.incident.check_fixtures
```

## MCP 工具服务

六类只读工具也提供独立的 stdio MCP 入口，复用现有权限、范围和证据校验，可连接支持本地 MCP 服务的客户端：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-mcp.txt
.\.venv\Scripts\python.exe mcp_server.py --demo --case case_001
```

客户端负责启动该进程并通过 stdin/stdout 调用工具；演示模式无需模型 Key 或数据库。真实服务模式沿用访问令牌及服务登记，并在启动时固定服务和时间范围。客户端配置、工具列表及预算边界见 [MCP 接入说明](examples/mcp-tools.md)。

## 本地完整运行

Web 运行需要 Docker Desktop、PostgreSQL，以及 **Node.js 20.19+（20.x）或 22.12+**。在仓库根目录、完成 Python 依赖安装后准备配置和本地演示身份：

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
.\.venv\Scripts\python.exe scripts/setup_demo_auth.py
```

按需编辑本项目 `.env`：

| 配置 | 用途 |
| --- | --- |
| `MODEL`、`MODEL_BASE_URL` | 诊断模型及 OpenAI 兼容接口地址 |
| `MODEL_API_KEY` 或 `DASHSCOPE_API_KEY` | 真实模型调用凭据 |
| `POSTGRES_DSN` | 工单、报告、事件与恢复数据的数据库连接 |
| `INCIDENT_SERVICES_FILE` | 真实服务观测与修复能力登记文件 |
| `INCIDENT_CHECKPOINT_MODE` | 默认 `off`；设为 `postgres_v1` 为新运行开启恢复 |

启动数据库与后端：

```powershell
docker compose -f docker-compose.local.yml up -d --wait --wait-timeout 300 postgres
.\.venv\Scripts\python.exe local_run.py check
.\.venv\Scripts\python.exe local_run.py init
.\.venv\Scripts\python.exe local_run.py backend
```

另开终端，进入仓库的前端目录：

```powershell
cd front/agent_front
npm ci
npm run dev
```

默认前端地址为 <http://127.0.0.1:5174>，后端接口文档为 <http://127.0.0.1:8003/docs>。从本地 `.demo-credentials.local.json` 选取一个身份的 `token` 填入页面进行认证，业务数据按租户和用户隔离。配置真实模型后发起诊断会调用付费接口。

自由工单需要登记真实观测源，未绑定来源时保留信息缺口。pgvector 手册检索还需登记 `runbook_rag` 并显式导入资料，步骤见[排障手册 RAG](examples/runbook-rag.md)。详细环境配置、身份与服务接入见[本地启动说明](README_LOCAL.md)。使用 `local_run.py` 时，已有 `.env.local` 会优先覆盖进程环境变量，请一并核对。

## 代码结构

```text
app/
├── api/             # 身份、工单、运行、SSE、手册与修复接口
├── workflow/v2/     # LangGraph 编排、自主取证、诊断、审阅与返工
├── runtime/         # 预算、调用账本衔接与运行上下文
├── tools/           # 工具契约、参数与范围校验、查询去重
├── providers/       # 真实观测源、历史来源与合成数据适配
├── evidence/        # 证据快照、字段级引用与校验
├── knowledge/       # 手册切分、导入与 pgvector 检索
├── storage/         # 工单、运行、检查点及修复记录持久化
└── repairs/         # 人工提案、审批、执行与恢复验证
front/agent_front/   # Vue 3 前端
scripts/             # 诊断、接入、验证与评估入口
tests/               # 回归与集成测试
evals/               # 评估协议、数据集与已提交结果摘要
archive/             # 旧版源码与历史实验
```

当前后端与统一 CLI 默认使用 `autonomous_v2 / closed_loop`。旧版诊断链路已归档，恢复方式见[旧版归档说明](archive/legacy/README.md)。

## 文档导航

| 想了解什么 | 阅读入口 |
| --- | --- |
| 按顺序阅读项目 | [项目阅读导航](examples/README.md) |
| 架构、模块职责与四个角色 | [架构与代码导览](examples/architecture.md) |
| 安装、配置和服务接入 | [本地启动说明](README_LOCAL.md) |
| 将现有只读工具接入 MCP 客户端 | [MCP 工具服务](examples/mcp-tools.md) |
| 手册上传、切分和向量检索 | [排障手册 RAG](examples/runbook-rag.md) |
| 检查点、调用账本与恢复边界 | [检查点接入说明](examples/checkpoint-recovery.md) |
| 报告后补充信息并继续诊断 | [追加信息与关联诊断](examples/followup-diagnosis.md) |
| 指标含义、评估条件与已知局限 | [评估阅读指南](examples/evaluation-guide.md) |
| 诊断、验证、实验与统计命令 | [脚本导航](scripts/README.md) |
| 本机演示与历次部署验收 | [v2 演示与验收记录](examples/current-v2.md) |
| 图编排迁移与行为对照 | [LangGraph 迁移说明](examples/langgraph-migration.md) |

仓库提供源码、示例和已提交的评估摘要；`output/` 原始运行记录、本地数据库、凭据和已启动的演示环境需自行准备。历史材料中的成绩与运行状态属于各自记录的版本和预算。

# OpsPilot

**面向单团队的 AIOps 故障诊断与受控修复平台。** OpsPilot 接收 Alertmanager 告警并自动建单，在授权范围内查询指标、日志和变更记录。值班员可以沿着报告里的引用检查证据，决定是否补查、审批修复或确认结案。

[快速体验](#快速体验) · [工作流程](#工作流程) · [本地完整运行](#本地完整运行) · [验证与评估](#验证与评估) · [文档导航](#文档导航) · [开发协作](AGENTS.md)

## 快速体验

以下 PowerShell 命令均在仓库根目录执行。第一次使用建议先运行一个离线案例，只需要 Python 3.12 和项目依赖。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:PYTHONUTF8 = '1'
.\.venv\Scripts\python.exe main.py --fake --case case_001 --output output/v2-demo
```

在 `output/v2-demo/` 打开同一运行 ID 的 Markdown 报告和 JSON 记录。先看报告里的判断，再按证据编号核对观测时间和数值。`--fake` 使用合成数据和脚本模型，走完整的诊断与审阅流程，无需 API Key、数据库或 Docker。

| 想做什么 | 入口 |
| --- | --- |
| 在浏览器浏览工单、报告和手册 | 安装 Node.js 20.19+（20.x）或 22.12+，运行下方两条命令后打开 `output/incident-demo.html` |
| 验证告警触发、双服务建单、诊断和恢复 | [隔离演练](OpsPilot-V1.0运行手册.md#先跑隔离验证)，需要 Go、Docker Desktop 和本机镜像 |
| 部署带队列的完整工作台 | [单机运行手册](OpsPilot-V1.0运行手册.md)，需要独立的工单库、控制库和服务登记 |
| 维护已配置的 Windows 常驻实例 | [先检查实例状态](README_LOCAL.md#常驻实例)，避免重复启动后端 |

```powershell
npm.cmd --prefix front/agent_front ci
npm.cmd --prefix front/agent_front run build:demo
```

## 工作流程

```mermaid
flowchart LR
    AM[Alertmanager] --> Go[Go 接收器]
    Go -->|去重与持久化派发| T[工单]
    UI[工作台] -->|人工登记| T
    T -->|人工发起或规则授权| Q[诊断准入与队列]
    Q --> A[只读取证与诊断]
    A --> R[审阅与引用校验]
    R -->|预算内补查或修订| A
    R --> H[人工核查]
    H -->|符合条件| P[提案与审批]
    P -->|显式执行| V[验证恢复]
    V --> H
    H -->|业务恢复已确认| C[结案]
```

**示例**　索引 Worker 连续两次出现 `up=0`，只能确认这两次抓取失败。值班员还需查看活跃进程、积压任务、索引成功记录和业务请求结果。缺少独立证据时，报告应保留待核实项。告警恢复后，原工单仍可继续调查。

### 核心设计

| 环节 | 实现与边界 |
| --- | --- |
| 告警与变更 | [Go 控制服务](control/) 按来源凭据和标签匹配服务。相同告警实例重复投递时复用派发 ID，恢复先到时保留恢复记录。永久失败可人工重试并记录原因。 |
| 服务与队列 | [FastAPI](app/api/) 校验身份和工单归属。[PostgreSQL 队列](app/storage/queue.py) 保存请求键、工单修订、租约和预算，限制全局并发、单服务并发及积压量。 |
| 诊断与审阅 | [LangGraph 诊断引擎](app/workflow/v2/) 编排调查、诊断、审阅和质疑四个角色。工具只读取已登记的观测源，结论绑定字段级引用。最多返工一轮，共用原预算。 |
| 中断恢复 | [检查点与调用账本](examples/checkpoint-recovery.md) 记录运行进度和已消耗的预算。外部响应不明确时转人工核查，避免重复扣费。 |
| 人工处置 | [Vue 3 工作台](front/agent_front/) 通过 SSE 展示进度，支持追加证据、关联诊断和回放。符合条件的报告可提交[受控修复提案](examples/controlled-repair.md)，审批、执行、验证和结案分开记录。 |

V1.0 是平台版本，`autonomous_v2` 是诊断引擎。单机部署使用一个 Python 后端进程，每个工单库只运行一个调度实例。自动诊断默认关闭，开启时按服务、规则、严重度、有效期、冷却时间和预算授权。真实模型和向量化请求可能计费。独立的[预发 Worker 规则](README_LOCAL.md#预发-worker-规则路径)可执行预授权动作，默认关闭。

## 本地完整运行

先按用途选一条路径。通用启动器与已部署实例都可能使用 `tmp/opspilot-v1/`，并行开发时应分开运行目录、数据库和端口。

| 模式 | 工作台与 API | 告警接收器 | 启动入口 |
| --- | --- | --- | --- |
| V1.0 新建单机实例 | 同源 `15175` | `18092` | [scripts/opspilot.py](scripts/opspilot.py) |
| 已配置的 Windows 实例 | 同源 `5174` | `8091` | [scripts/opspilot_site.py](scripts/opspilot_site.py) 和登录任务 |
| 前后端分离开发 | Vite `5174`，API 默认 `8003` | 另行配置 | [local_run.py](local_run.py) |

完整部署需要 Python 3.12、Go 1.25+、Node.js 和 PostgreSQL。先准备[运行手册](OpsPilot-V1.0运行手册.md#常驻实例准备)里的数据库、身份、路由和环境变量。新建实例可使用以下命令，`OPSPILOT_HOME` 需指向独立目录。

```powershell
$env:OPSPILOT_HOME = Join-Path $PWD 'tmp/opspilot-dev'
npm.cmd --prefix front/agent_front ci
.\.venv\Scripts\python.exe scripts/opspilot.py build
.\.venv\Scripts\python.exe scripts/opspilot.py check
.\.venv\Scripts\python.exe scripts/opspilot.py up
```

`up` 在前台监督进程。使用相同的环境变量，在另一终端运行 `status` 或 `down`。工作台和接收器各有 `/readyz`，队列与告警指标通过各自受保护的 `/metrics` 查看。工作台登录使用本机签发的访问令牌。

## 验证与评估

- **日常开发**　[AGENTS.md](AGENTS.md) 列出按改动选择的验证命令。[CI](.github/workflows/checks.yml) 覆盖 Go、Python、MCP、前端和隔离 PostgreSQL 集成测试。
- **版本验收**　[开发计划与记录](OpsPilot-V1.0开发计划.md) 包含双服务隔离演练、重启续派、备份恢复和一次真实模型人工复核。隔离环境使用真实监控规则和测试端点。模型审阅通过仍需核对业务证据。
- **诊断质量**　2026 年 10 月的[冻结配对实验](evals/frozen-version-validation-20261018.json)中，v2 在 22 次运行中未出现最终结构、引用或审阅契约中断。另一次[跨案例评测](evals/rca-cross-case-scorecard-20261018.json)覆盖 8 个合成案例，每例重复 3 次，24 次中有 21 次根因内容被判正确。该结果采用非盲 AI 裁决，不能据此推算生产准确率。详见[评分口径与复现](examples/evaluation-guide.md)。

## 文档导航

| 主题 | 文档 |
| --- | --- |
| 开发与部署 | [Windows 本地启动](README_LOCAL.md) · [V1.0 运行手册](OpsPilot-V1.0运行手册.md) · [生产试点方案](AIOps生产试点实施方案.md) |
| 工程结构 | [架构与代码导览](examples/architecture.md) · [脚本导航](scripts/README.md) · [归档说明](archive/legacy/README.md) |
| 业务接入 | [服务登记模板](examples/services.example.json) · [Grafana 与工单图表](front/agent_front/README.md#grafana-监控与工单观测图表) · [MCP 只读工具](examples/mcp-tools.md) |
| 诊断与知识 | [补充信息与关联诊断](examples/followup-diagnosis.md) · [手册与 pgvector](examples/runbook-rag.md) · [LangGraph 迁移](examples/langgraph-migration.md) |
| 结果复核 | [实验设计与复现](evals/rca-cross-case-validation-20261018.json) · [历史演示与验收记录](examples/current-v2.md) |

仓库包含源码、示例和已提交的评估摘要。本机凭据、部署配置、数据库备份及 `output/` 原始报告留在各自运行环境。

# OpsPilot V1.2 · 故障事件与联合诊断

**面向单团队的 AIOps 故障诊断与受控修复平台。** OpsPilot 接收 Alertmanager 告警，按服务端规则归组和建单。值班员可以发起只读诊断，核对报告引用的指标、日志和变更，再决定是否补查、审批修复或结案。

**聚合默认关闭。** 开启后，同一服务内明确登记的一组信号可以共享一张主工单。严重和未知等级立即派发，值班员可从任意成员核查建单依据、标记误合并或发起联合诊断。仓库为开发版本，已部署制品另行核对。

[快速体验](#快速体验) · [目录导览](#目录导览) · [工作流程](#工作流程) · [告警演练](#告警风暴演练) · [压测数据](#v11-隔离压测) · [本地运行](#本地完整运行) · [文档导航](#文档导航)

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
| 验证告警触发、双服务建单、诊断和恢复 | [隔离演练](docs/runbooks/OpsPilot-V1.0运行手册.md#先跑隔离验证)，需要 Go、Docker Desktop 和本机镜像 |
| 核对同一事件的成员、主工单、证据和回退 | [V1.2 运行手册](docs/runbooks/OpsPilot-V1.2运行手册.md) · [开发分支实测](docs/plans/OpsPilot-V1.2实施记录.md) |
| 重放告警风暴、验证 Redis 降级和跨服务派发 | [V1.1 演练与运行手册](docs/runbooks/OpsPilot-V1.1运行手册.md) · [开发计划与验收记录](docs/plans/OpsPilot-V1.1开发计划.md) |
| 部署带队列的完整工作台 | [单机运行手册](docs/runbooks/OpsPilot-V1.0运行手册.md)，需要独立的工单库、控制库和服务登记 |
| 维护已配置的 Windows 常驻实例 | [先检查实例状态](README_LOCAL.md#常驻实例)，避免重复启动后端 |

```powershell
npm.cmd --prefix front/agent_front ci
npm.cmd --prefix front/agent_front run build:demo
```

## 目录导览

第一次读代码，可以跟着一条告警走。先看 [Go 如何接收](control/server.go)，再看 [Python 如何建单](app/api/control_bridge.py)，最后看[工作台如何展示工单](front/agent_front/src/IncidentPanel.vue)。诊断从 [LangGraph 节点编排](app/workflow/v2/graph.py)读起。

| 用途 | 目录与入口 |
| --- | --- |
| 接收与派发 | [control/](control/README.md) · Go 服务、控制库、Redis 热点统计 |
| 工单与诊断 | [app/](app/) · FastAPI、队列、Agent、证据和受控修复 |
| 工作台 | [front/agent_front/](front/agent_front/README.md#按页面查代码) · Vue 页面、报告、SSE 与后端接口 |
| 启动与运维 | [scripts/](scripts/README.md) · 启停、服务登记、隔离演练与报告复核 |
| 监控与接入 | [monitoring/](monitoring/) · Grafana 看板　[examples/](examples/README.md) · 配置模板和专题说明 |
| 回归与评估 | [tests/](tests/) · Python 回归　[fixtures/](fixtures/) · 案例输入　[evals/](evals/README.md) · 评估方法与结果 |
| 运行与版本 | [docs/runbooks/](docs/runbooks/) · 操作手册　[docs/plans/](docs/plans/) · 计划与验收 |
| 历史资料 | [archive/](archive/) · 退役源码与实验记录，不参与当前运行 |

根目录保留三个 Python 入口。[main.py](main.py) 运行单次诊断，[local_run.py](local_run.py) 启动分离开发环境，[mcp_server.py](mcp_server.py) 提供只读工具。常驻部署另见[本地完整运行](#本地完整运行)。

Go 测试和源码放在一起，文件名以 `_test.go` 结尾。修改前可查[开发协作指南](AGENTS.md#按改动定位)，了解对应测试。

## 工作流程

### 接收与建单

```mermaid
flowchart LR
    AM[Alertmanager] --> Go[Go 接收器]
    Go -->|实例、可选事件和建单决策| DB[(PostgreSQL 控制库)]
    DB -->|领取任务| D[Go 派发器]
    D -->|幂等建单| T[Python 工单服务]
    Go -.->|提交后统计| Redis[(可选 Redis)]
    Redis -.->|热点与配额| D
    Redis -.->|经服务端查询| UI[工作台]
    UI -->|人工登记| T
```

Webhook 返回 `202` 时，接收器已提交匹配的条目。看响应里的 `accepted`、`ignored` 和 `truncated`，再到告警中心核对派发状态及关联工单。来源、服务、环境、指纹和触发时间相同的 `firing` 重投会增加通知计数，同一实例或事件至多创建一个派发任务。`resolved` 先到时不会建单，恢复通知也不会自动结案。

### 从告警查到主工单

1. 打开告警中心，选择登记的服务和环境。未命中策略的告警仍独立建单，事件成员共享同一派发 ID。
2. 打开“故障事件”，核对策略版本、活动数、截止时间和时间线。阈值事件到期仍有活动信号时兜底建单。标记误合并会封窗，既有成员与历史报告保留。
3. 收到回执后，从任一成员进入主工单。联合诊断冻结当时的修订与最多 20 条明细，报告列明省略项和新变化。关联工单固定服务、环境与版本，监控恢复和人工结案单独记录。

用以下命令在新建的隔离库重放两条相关告警及重投。环境与镜像要求见 [V1.2 演练](docs/runbooks/OpsPilot-V1.2运行手册.md#1-重放一组告警)。

```powershell
$env:PYTHONPATH = (Resolve-Path -LiteralPath 'app').Path
$env:PYTHONUTF8 = '1'
.\.venv\Scripts\python.exe scripts/rehearse_v12.py --scenario smoke --seed 42
```

### 诊断与处置

```mermaid
flowchart LR
    T[工单] -->|人工发起或规则授权| Q[诊断准入与队列]
    Q --> A[只读取证与诊断]
    A --> R[审阅与引用校验]
    R -->|预算内补查或修订| A
    R --> H[人工核查]
    H -->|符合条件| P[提案与审批]
    P -->|显式执行| V[验证恢复]
    V --> H
    H -->|业务恢复已确认| C[结案]
```

索引 Worker 连续两次出现 `up=0`，只能确认这两次抓取失败。值班员还需查看活跃进程、积压任务、索引成功记录和业务请求结果。缺少独立证据时，报告应保留待核实项。执行修复前还要核对服务登记和当前异常，证据过期或不足时停止执行。

### 核心设计

| 环节 | 实现与边界 |
| --- | --- |
| 告警与变更 | [Go 控制服务](control/) 按来源凭据和标签匹配服务。相同告警实例重复投递时复用派发 ID，恢复先到时保留恢复记录。永久失败可人工重试并记录原因。 |
| 热点治理 | [共享派发池](control/pool.go) 按路由轮转。[Redis 统计与限流](control/hotspot.go) 可选，按服务统计最近一分钟的触发、恢复与新增派发。工作台按登记规则跨页筛选。Redis 中断时保留 PostgreSQL 持久化和派发。 |
| 服务与队列 | [FastAPI](app/api/) 校验身份和工单归属。[PostgreSQL 队列](app/storage/queue.py) 保存请求键、工单修订、租约和预算，限制全局并发、单服务并发及积压量。 |
| 诊断与审阅 | [LangGraph 诊断引擎](app/workflow/v2/) 编排调查、诊断、审阅和质疑四个角色。工具只读取已登记的观测源，结论绑定字段级引用。最多返工一轮，共用原预算。 |
| 中断恢复 | [检查点与调用账本](examples/checkpoint-recovery.md) 记录运行进度和已消耗的预算。外部响应不明确时转人工核查，避免重复扣费。 |
| 人工处置 | [Vue 3 工作台](front/agent_front/) 通过 SSE 展示进度，支持追加证据、关联诊断和回放。符合条件的报告可提交[受控修复提案](examples/controlled-repair.md)，审批、执行、验证和结案分开记录。 |

V1.2 沿用 `autonomous_v2` 诊断引擎。事件自动准入还要求 `allow_events` 和同一规则覆盖全部成员，事件来源工单禁止执行修复。单机部署使用一个 Python 后端进程，每个工单库只运行一个调度实例。自动诊断默认关闭，开启时按服务、规则、严重度、有效期、冷却时间和预算授权。真实模型和向量化请求可能计费。独立的[预发 Worker 规则](README_LOCAL.md#预发-worker-规则路径)可执行预授权动作，默认关闭。

## 告警风暴演练

完成上面的 Python 依赖安装后，准备 Go 1.26+、Node.js、Docker 和[手册列出的本地镜像](docs/runbooks/OpsPilot-V1.1运行手册.md#1-先跑一次小规模对账)。下面的命令使用随机回环端口、临时数据库和离线模型，不连接业务服务。

```powershell
npm.cmd --prefix front/agent_front ci
npm.cmd --prefix front/agent_front run build
.\.venv\Scripts\python.exe scripts/rehearse_v11.py --scenario smoke --seed 42 --batch-write --workers 2 --mode observe
```

打开控制台打印的 `summary.json`。这组输入包含 100 条通知，预期得到 10 个告警实例、10 张工单和 0 个对账差异。10 条 `NOT_AUTHORIZED` 表示测试服务未授权自动诊断。检查 `outcome` 是否为 `passed`。

### 如何使用热点数据

告警中心按服务和环境展示最近 12 个已结束的五秒窗口。触发通知多、新增派发少时，先查重复投递。新增派发多、积压持续增加时，先查最老任务的等待时间和派发错误。点击规则可跨页筛选相关告警。

| `OPSPILOT_HOTSPOT_MODE` | 对派发的影响 |
| --- | --- |
| `off`（默认） | 不连接 Redis。告警和派发任务由 PostgreSQL 保存。 |
| `observe` | 统计热点和预计限流次数，照常派发。已配置的 [Windows 常驻站点](README_LOCAL.md#v11-常驻观察模式)使用此模式。 |
| `enforce` | 按服务配额延后派发。Redis 异常时使用进程内保守配额，待派发任务仍保存在 PostgreSQL。 |

批写、共享派发池和单服务自动诊断积压上限可独立启用。详见[配置与默认值](docs/runbooks/OpsPilot-V1.1运行手册.md#2-分步启用)和 [Grafana 看板](monitoring/opspilot-v11.json)。

## V1.1 隔离压测

本机用合成告警重放，Go 开启批写和 4 个派发 Worker，Redis 关闭，工单写入真实隔离 PostgreSQL，自动诊断未授权。突发和稳态共 18 个窗口、30 万条通知、162,003 张工单，逐项核对未发现漏单或重复建单。下表只展示独立告警，数值取三轮中位数。

| 负载 | 接收 P95 | 实际建单速度 | 停发后排空 |
| --- | ---: | ---: | ---: |
| 每秒 100 条，每批 20 条，持续 5 分钟 | 10.94 ms | 100 张/秒 | 0.18 秒 |
| 每秒 1,000 条，单条请求，持续 10 秒 | 5.18 ms | 246 张/秒 | 31.05 秒 |
| 每秒 1,000 条，每批 20 条，持续 10 秒 | 10.45 ms | 255 张/秒 | 29.97 秒 |

以每秒 1,000 条、每批 20 条为例，接收 P95 为 10.45 ms，停止发送后还需约 30 秒才能完成建单。表中数字仅适用于上述隔离场景，不能推算付费诊断吞吐或东京实际流量。详见[完整数据与取舍](docs/plans/OpsPilot-V1.1开发计划.md#6-交付记录)和[复现步骤](docs/runbooks/OpsPilot-V1.1运行手册.md#6-重放整套验收)。

## 本地完整运行

先按用途选一条路径。通用启动器与已部署实例都可能使用 `tmp/opspilot-v1/`，并行开发时应分开运行目录、数据库和端口。

| 模式 | 工作台与 API | 告警接收器 | 启动入口 |
| --- | --- | --- | --- |
| 新建单机实例 | 同源 `15175` | `18092` | [scripts/opspilot.py](scripts/opspilot.py) |
| 已配置的 Windows 实例 | 同源 `5174` | `8091` | [scripts/opspilot_site.py](scripts/opspilot_site.py) 和登录任务 |
| 前后端分离开发 | Vite `5174`，API 默认 `8003` | 另行配置 | [local_run.py](local_run.py) |

从当前源码构建需要 Python 3.12、Go 1.26+、Node.js 和 PostgreSQL。先准备[运行手册](docs/runbooks/OpsPilot-V1.0运行手册.md#常驻实例准备)里的数据库、身份、路由和环境变量。Redis 默认关闭。并发、批量写入与热点统计的配置见 [V1.1 运行手册](docs/runbooks/OpsPilot-V1.1运行手册.md)。新建实例可使用以下命令，`OPSPILOT_HOME` 需指向独立目录。

```powershell
$env:OPSPILOT_HOME = Join-Path $PWD 'tmp/opspilot-dev'
npm.cmd --prefix front/agent_front ci
.\.venv\Scripts\python.exe scripts/opspilot.py build
.\.venv\Scripts\python.exe scripts/opspilot.py check
.\.venv\Scripts\python.exe scripts/opspilot.py up
```

`up` 在前台监督进程。使用相同的环境变量，在另一终端运行 `status` 或 `down`。工作台和接收器各有 `/readyz`，队列与告警指标通过各自受保护的 `/metrics` 查看。工作台登录使用本机签发的访问令牌。

## 验证与评估

- **日常开发**　[AGENTS.md](AGENTS.md) 列出按改动选择的验证命令。[CI](.github/workflows/checks.yml) 覆盖 Go 竞态检测、Python、MCP、前端和隔离 PostgreSQL、Redis 集成测试。
- **版本验收**　[V1.1 记录](docs/plans/OpsPilot-V1.1开发计划.md#6-交付记录)包含重复投递、跨服务派发、Redis 降级和回退演练。[V1.0 记录](docs/plans/OpsPilot-V1.0开发计划.md)保留双服务演练、重启续派、备份恢复和一次真实模型人工复核。模型审阅通过仍需核对业务证据。
- **诊断质量**　2026 年 10 月的[冻结配对实验](evals/frozen-version-validation-20261018.json)中，v2 在 22 次运行中未出现最终结构、引用或审阅契约中断。另一次[跨案例评测](evals/rca-cross-case-scorecard-20261018.json)覆盖 8 个合成案例，每例重复 3 次，24 次中有 21 次根因内容被判正确。该结果采用非盲 AI 裁决，不能据此推算生产准确率。详见[评分口径与复现](examples/evaluation-guide.md)。

## 文档导航

| 主题 | 文档 |
| --- | --- |
| 部署与恢复 | [Windows 本地启动](README_LOCAL.md) · [基础部署与备份](docs/runbooks/OpsPilot-V1.0运行手册.md) · [热点、限流与回退](docs/runbooks/OpsPilot-V1.1运行手册.md) |
| 计划与验收 | [生产试点方案](docs/plans/AIOps生产试点实施方案.md) · [V1.0 双服务验收](docs/plans/OpsPilot-V1.0开发计划.md) · [V1.1 告警风暴治理](docs/plans/OpsPilot-V1.1开发计划.md) |
| V1.2 开发与验证 | [运行手册](docs/runbooks/OpsPilot-V1.2运行手册.md) · [隔离验证记录](docs/plans/OpsPilot-V1.2实施记录.md) · [V1.2 告警降噪与故障事件聚合](docs/plans/OpsPilot-V1.2开发计划.md) · [A 阶段任务书](docs/tasks/OpsPilot-V1.2-A.md) · [多会话协作](AGENTS.md#多会话协作) |
| 工程结构 | [架构与代码导览](examples/architecture.md) · [脚本导航](scripts/README.md) · [归档说明](archive/legacy/README.md) |
| 业务接入 | [服务登记模板](examples/services.example.json) · [Grafana 与工单图表](front/agent_front/README.md#grafana-监控与工单观测图表) · [MCP 只读工具](examples/mcp-tools.md) |
| 诊断与知识 | [补充信息与关联诊断](examples/followup-diagnosis.md) · [手册与 pgvector](examples/runbook-rag.md) · [LangGraph 迁移](examples/langgraph-migration.md) |
| 结果复核 | [实验设计与复现](evals/rca-cross-case-validation-20261018.json) · [历史演示与验收记录](examples/current-v2.md) |

本机的 `tmp/opspilot-v1/` 存放常驻制品、配置和备份，`output/` 存放原始报告，`logs/` 存放日志。这些目录和本机凭据不随仓库分发。

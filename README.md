# OpsPilot · 告警治理与智能运维平台

OpsPilot 帮助值班团队把重复告警归并成可跟进的工单。Go 接收 Alertmanager 通知，按服务和环境识别告警、归组事件并可靠派发。Python 管理工单和诊断队列，Agent 查询已授权的数据源，给出带证据引用的判断和建议。值班员核实业务恢复后结案。

**技术栈**　Go · pgx / sqlc · Python · FastAPI · LangGraph · PostgreSQL · Redis（可选）· Vue 3 · Prometheus / Alertmanager · Docker

[快速体验](#快速体验) · [工作流程](#工作流程) · [多服务接入](#多服务接入) · [云端部署](#云端部署与独立工作台) · [本地运行](#本地完整运行) · [性能数据](#v12-隔离验收) · [源码导览](#目录导览) · [文档导航](#文档导航)

| 场景 | OpsPilot 如何处理 | 验证范围 |
| --- | --- | --- |
| 同一故障持续告警 | 识别重复投递，按策略把相关实例归到一张主工单 | [隔离回放](#v12-隔离验收)中，1,000 个实例对应的工单从 1,000 张降至 100 张 |
| 多个服务共用告警规则 | 先按凭据选路由，再匹配服务、环境和规则 | [订单与支付双服务演练](#多服务接入)中，相同指纹和触发时间的告警各建一单 |
| 值班电脑离线 | 云端保存告警和待派发任务，工作台重连后按原 ID 补交 | [隔离演练](deploy/cloud/README.md#从隔离冒烟开始)覆盖离线补交，[DocPilot 试接](#docpilot-单规则试接)验证了合成告警的接收、建单和恢复 |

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
| 接入自己的服务 | 从[服务登记示例](deploy/profiles/services/orders.json)开始，按[多服务接入指南](deploy/profiles/README.md)准备路由和独立凭据 |
| 在浏览器浏览工单、报告和手册 | 安装 Node.js 20.19+（20.x）或 22.12+，运行下方两条命令后打开 `output/incident-demo.html` |
| 验证告警触发、双服务建单、诊断和恢复 | [隔离演练][V1.0运行手册-先跑隔离验证]，需要 Go、Docker Desktop 和本机镜像 |
| 重放两条相关告警，核对成员与主工单 | [V1.2 隔离演练][V1.2运行手册-1-重放一组告警] · [复验结果][V1.2主会话验收记录] |
| 重放告警风暴、验证 Redis 降级和跨服务派发 | [V1.1 演练与运行手册][V1.1运行手册] · [开发计划与验收记录][V1.1开发计划] |
| 验证云端接收、SSH 和离线补交 | [V1.3 隔离冒烟](deploy/cloud/README.md#从隔离冒烟开始)，需要独立测试环境和 Docker 本地镜像 |
| 部署带队列的完整工作台 | [单机运行手册][V1.0运行手册]，需要独立的工单库、控制库和服务登记 |
| 维护已配置的 Windows 常驻实例 | [先检查实例状态](README_LOCAL.md#常驻实例)，避免重复启动后端 |

```powershell
npm.cmd --prefix front/agent_front ci
npm.cmd --prefix front/agent_front run build:demo
```

## 目录导览

跟着一条告警读代码，从 [Go 接收](control/internal/httpapi/server.go) 到[归组策略](control/internal/event/policy.go)、[事务写入](control/internal/postgres/event_store.go)与[工单派发](control/internal/dispatch/bridge.go)，再到 [Python 幂等建单](app/api/control_bridge.py) 和[工作台事件详情](front/agent_front/src/EventView.vue)。联合诊断从[事件上下文](app/workflow/event_context.py)和 [LangGraph 节点编排](app/agents/graph.py)读起。

| 用途 | 目录与入口 |
| --- | --- |
| 接收与派发 | [control/](control/README.md) · Go 服务、控制库、Redis 热点统计 |
| 工单与诊断 | [Python 代码导览](app/README.md) · FastAPI、队列、Agent、证据和人工结案 |
| 工作台 | [front/agent_front/](front/agent_front/README.md#按页面查代码) · Vue 页面、报告、SSE 与后端接口 |
| 启动与运维 | [scripts/](scripts/README.md) · 启停、服务登记、部署演练与前端核验 |
| 性能测试 | [benchmarks/](benchmarks/README.md) · 告警回放、事件聚合、故障演练与[性能对照结果](benchmarks/results/README.md) |
| 配置与部署 | [config/](config/README.md) · 本机配置索引　[deploy/profiles/](deploy/profiles/README.md) · 多服务模板　[deploy/cloud/](deploy/cloud/README.md) · 云端控制服务 |
| 监控与接入 | [monitoring/](monitoring/) · Grafana 看板　[examples/](examples/README.md) · 配置模板和专题说明 |
| 回归与评估 | [tests/](tests/) · Python 回归　[fixtures/](fixtures/README.md) · 案例与契约　[evals/](evals/README.md) · 评估方法与结果 |

根目录保留三个 Python 入口。[main.py](main.py) 运行单次诊断，[local_run.py](local_run.py) 启动分离开发环境，[mcp_server.py](mcp_server.py) 提供只读工具。常驻部署另见[本地完整运行](#本地完整运行)。

Go 测试和源码放在一起，文件名以 `_test.go` 结尾。修改前可查[开发协作指南](AGENTS.md#按改动定位)，了解对应测试。

## 工作流程

### 接收与建单

```mermaid
flowchart TB
    P[Prometheus] --> AM[Alertmanager]
    subgraph control [控制服务]
        G[Go 接收器] -->|同一事务写入| DB[(PostgreSQL 控制库<br/>告警、事件、派发任务)]
        DB -->|按租约领取| D[Go 派发器]
        G -.->|提交后统计| R[(可选 Redis)]
        R -.->|热点与配额| D
    end
    subgraph workbench [工作台]
        T[FastAPI 工单服务] --> W[(PostgreSQL 工单库<br/>工单、诊断队列、证据)]
        W -->|诊断任务| A[LangGraph Agent]
        A -->|报告与引用| W
        UI[Vue 工作台] -->|发起诊断、核查和结案| T
        T -->|SSE 进度| UI
    end
    AM -->|Webhook| G
    D -->|携带派发 ID| T
    T -->|返回同一 ID| D
```

排查一条告警时，可以依次核对三个结果。

1. **是否接收**　一次 Webhook 可包含多条告警。Go 在匹配条目持久化后返回 `202`。响应中的 `accepted` 统计匹配条目，包含重投。`ignored` 统计未匹配条目，`truncated` 来自上游报告的截断数。
2. **是否需要建单**　来源、服务、环境、指纹和触发时间共同标识告警实例。重复的 `firing` 更新计数，已有派发任务复用原 ID。`resolved` 先到只记录恢复。启用归组后，多个实例可共享一张主工单。
3. **是否交付**　Go 从控制库领取任务，Python 按派发 ID 幂等建单。回执丢失时重试沿用原 ID，进程退出后未完成的任务可在租约到期后重新领取。工作台核对工单和回执，业务是否恢复由值班员另行确认。

### 从告警查到主工单

事件归组默认关闭。例如，索引队列积压和索引失败可以按同一策略归到一张主工单。设置 `OPSPILOT_EVENT_MODE=active` 并通过 `OPSPILOT_EVENT_RULES_FILE` 指定[事件规则](examples/opspilot-v12-events.json)后，只有命中策略的新实例才会归组。重投同一实例不会增加成员数。归组和 Redis 热点统计可独立开关。

| 建单策略 | 什么时候派发 |
| --- | --- |
| `immediate` | 事件首次触发时 |
| `threshold` | 不同的活动实例数量达到阈值时，或到期时仍有活动成员 |
| `record_only` | 默认只记录事件，值班员可人工提单 |

三种策略都优先处理 `critical`、`high` 和 `unknown`。事件还没有派发任务时，这些等级会在本次事务中创建任务。已有任务始终复用原 ID。关闭聚合后，历史事件成员仍能更新和恢复，未决阈值事件仍会到期检查。

1. 打开告警中心，选择登记的服务和环境。未命中策略的告警仍独立建单，事件成员共享同一派发 ID。
2. 打开“故障事件”，核对策略版本、活动数、截止时间和时间线。阈值事件到期仍有活动信号时兜底建单。标记误合并会封窗，既有成员与历史报告保留。
3. 收到回执后，从任一成员进入主工单。联合诊断冻结当时的修订与最多 20 条明细，报告列明省略项和新变化。关联工单固定服务、环境与版本，监控恢复和人工结案单独记录。

准备好前端生产构建、Go 和本地 PostgreSQL 镜像后，用以下命令在隔离库重放告警。[演练手册][V1.2运行手册-1-重放一组告警]也提供了使用本机 PostgreSQL 工具的步骤。

```powershell
$env:PYTHONPATH = (Resolve-Path -LiteralPath 'app').Path
$env:PYTHONUTF8 = '1'
.\.venv\Scripts\python.exe -m benchmarks.events.run --scenario smoke --seed 42
```

查看命令输出目录中的 `summary.json`。预期 22 条触发和 2 条恢复对应 2 个实例、1 个事件、1 张已确认工单和 0 次自动诊断。监控已恢复，工单仍待人工核查。

### 诊断与人工核查

```mermaid
flowchart LR
    T[工单] -->|人工发起或规则授权| Q[诊断准入与队列]
    Q --> A[只读取证与诊断]
    A --> R[审阅与引用校验]
    R -->|预算内补查或修订| A
    R --> H[人工核查]
    H -->|需要补查| Q
    H -->|核实业务恢复| C[确认解决并保存经验]
```

索引 Worker 连续两次出现 `up=0`，只能确认这两次抓取失败。值班员还需查看活跃进程、积压任务、索引成功记录和业务请求结果。缺少独立证据时，报告应保留待核实项。

**诊断只读。** Agent 给出处理建议和证据，值班员在平台外处理故障，再回到工单补查、确认业务恢复并记录结案依据。旧版用户请先看[升级说明](README_LOCAL.md#从含修复模块的旧版升级)。

### 核心设计

| 环节 | 实现与边界 |
| --- | --- |
| 告警与变更 | [Go 控制服务](control/) 按来源凭据和标签匹配服务。相同告警实例重复投递时复用派发 ID，恢复先到时保留恢复记录。永久失败可人工重试并记录原因。 |
| 热点治理 | [共享派发池](control/internal/dispatch/pool.go) 按路由轮转。[Redis 统计与限流](control/internal/hotspot/tracker.go) 可选，按服务统计最近一分钟的触发、恢复与新增派发。工作台按登记规则跨页筛选。Redis 中断时保留 PostgreSQL 持久化和派发。 |
| 服务与队列 | [FastAPI](app/api/) 校验身份和工单归属。[PostgreSQL 队列](app/storage/queue.py) 保存请求键、工单修订、租约和预算，限制全局并发、单服务并发及积压量。 |
| 诊断与审阅 | [LangGraph 诊断引擎](app/agents/) 编排调查、诊断、审阅和质疑四个角色。工具只读取已登记的观测源，结论绑定字段级引用。最多返工一轮，共用原预算。 |
| 中断恢复 | [检查点与调用账本](examples/checkpoint-recovery.md) 记录运行进度和已消耗的预算。外部响应不明确时转人工核查，避免重复扣费。 |
| 人工核查 | [Vue 3 工作台](front/agent_front/) 通过 SSE 展示进度，支持追加证据、关联诊断和回放。值班员记录已确认原因、实际处理和验证结果，监控恢复不会自动结案。 |

**建单后，诊断仍需人工发起或命中自动授权。** 每个工单库只运行一个 Python 调度实例。单机模式默认关闭自动诊断，开启时按服务、规则、严重度、有效期、冷却时间和预算授权。事件自动诊断还要求 `allow_events` 和同一条有效授权覆盖全部成员。诊断引擎使用 `autonomous_v2`，真实模型和向量化请求可能计费。

## 多服务接入

接入已有 Prometheus 和 Alertmanager 的服务时，每个服务维护一份描述文件。[配置加载器](scripts/opspilot_profiles.py)在预检和启动时生成 Go 路由与 Python 服务登记。每个站点最多 64 条路由，原有路由也计入上限。

| 文件 | 维护内容 |
| --- | --- |
| [platform.json](deploy/profiles/platform.json) | 站点模式、服务清单和策略开关。已有站点设置 `include_existing: true`，保留原路由及取证登记 |
| [services/orders.json](deploy/profiles/services/orders.json) · [services/payments.json](deploy/profiles/services/payments.json) | 服务身份、环境、版本、负责人、告警规则、令牌前缀和指标查询 |
| `secrets/<名称>.json` | 各服务独立的凭据。单机需要六类令牌，独立工作台只持有建单、读取告警、重试派发和读取发布记录四类令牌 |

**同名告警如何分流**　订单和支付服务都可以使用 `ApiDown`。在 Alertmanager 中为它们配置独立的 receiver 和令牌，指向同一个 `POST /api/v1/webhooks/alertmanager`。接收器先按令牌确定服务范围，再筛选通知里的条目。转发时保留服务和环境标签，并开启 `send_resolved`。

**双服务隔离验证**　使用真实 Go、Python 和临时 PostgreSQL，以相同的规则名、指纹和触发时间模拟两套服务。触发、重投、恢复共发送 6 次 Webhook，每次都带两条告警。12 条中匹配 6 条，最终记录 2 个已恢复实例、2 张工单。两库按派发 ID 和服务核对，差异为 0，诊断运行 0 次。

查看[接入步骤](deploy/profiles/README.md)、[Go 分流测试](control/internal/httpapi/server_test.go)和[工作台跨服务授权测试](tests/tools/test_opspilot_profiles.py)。模板中的订单、支付服务仅用于演练。实际配置放在 `config/<站点>/`，校验通过后需协调两端重新加载。新增监控协议或独立网络还需相应的适配和连通性验证。

## 告警风暴演练

完成上面的 Python 依赖安装后，准备 Go 1.26+、Node.js、Docker 和[手册列出的本地镜像][V1.1运行手册-1-先跑一次小规模对账]。下面的命令使用随机回环端口、临时数据库和离线模型，不连接业务服务。

```powershell
npm.cmd --prefix front/agent_front ci
npm.cmd --prefix front/agent_front run build
.\.venv\Scripts\python.exe -m benchmarks.alerts.run --scenario smoke --seed 42 --batch-write --workers 2 --mode observe
```

打开控制台打印的 `summary.json`。这组输入包含 100 条通知，预期得到 10 个告警实例、10 张工单和 0 个对账差异。10 条 `NOT_AUTHORIZED` 表示测试服务未授权自动诊断。检查 `outcome` 是否为 `passed`。

### 如何使用热点数据

告警中心按服务和环境展示最近 12 个已结束的五秒窗口。触发通知多、新增派发少时，先查重复投递。新增派发多、积压持续增加时，先查最老任务的等待时间和派发错误。点击规则可跨页筛选相关告警。

| `OPSPILOT_HOTSPOT_MODE` | 对派发的影响 |
| --- | --- |
| `off`（默认） | 不连接 Redis。告警和派发任务由 PostgreSQL 保存。 |
| `observe` | 统计热点和预计限流次数，照常派发。已配置的 [Windows 常驻站点](README_LOCAL.md#v11-常驻观察模式)使用此模式。 |
| `enforce` | 按服务配额延后派发。Redis 异常时使用进程内保守配额，待派发任务仍保存在 PostgreSQL。 |

批写、共享派发池和单服务自动诊断积压上限可独立启用。详见[配置与默认值][V1.1运行手册-2-分步启用]和 [Grafana 看板](monitoring/opspilot-v11.json)。

## V1.2 隔离验收

**降噪样本**　在 100 组已标注的合成故障中，10,000 条触发通知包含 1,000 个不同实例。关闭聚合时确认 1,000 张工单，开启后确认 100 张，建单量减少 90%。逐组核对了成员、恢复状态和工单关联。实际降噪率取决于规则和故障分布。

**[性能对照](benchmarks/results/README.md)**　同机串行运行 45 轮，使用独立 PostgreSQL、批写和 4 个派发 Worker，关闭 Redis。共处理 137,700 次 HTTP 请求、479,700 条触发和 411,609 张工单，首投错误与对账差异均为 0。

| 负载与口径 | V1.1 基线 | V1.2 关闭聚合 | V1.2 开启聚合 |
| --- | ---: | ---: | ---: |
| 1,000 条/秒，单条请求，接收 P95 最慢一轮 | 3.460 ms | 3.494 ms | 11.032 ms |
| 1,000 条/秒，每批 20 条，接收 P95 最慢一轮 | 6.852 ms | 4.640 ms | 14.312 ms |
| 100 条/秒，独立告警持续 5 分钟，建单 P95 三轮中位数 | 69.114 ms | 56.672 ms | 59.402 ms |
| 冷服务混跑与单跑的建单 P95 比值，取最高值 | 2.5345 | 1.5539 | 0.9938 |

T01～T12 功能验收通过。V1.2 的 30 轮性能测试达标，V1.1 基线两轮冷服务比值超过 2，整套保留 `performance_missed`。突发测试测量接收延迟，工单异步交付，最长排空 19.916 秒。这些结果仅适用于本次隔离负载。详见[验收标准][V1.2开发计划-63-性能与放行]、[复验记录][V1.2主会话验收记录]与[复现步骤][V1.2运行手册-2-按场景验收]。

## 云端部署与独立工作台

V1.3 支持将控制服务部署在云端，工作台运行在值班电脑上。电脑离线时，云端继续接收告警和恢复通知，待派发任务保存在控制库。工作台重连后，派发器按原 ID 补交，已建单但丢失回执的请求也能安全重试。

| 位置 | 运行内容 | 边界 |
| --- | --- | --- |
| 阿里云 ECS | Go Control、独立 PostgreSQL 16、Redis 观察实例 | 控制库保存告警、恢复和待派发任务。数据库和 Redis 不发布宿主机端口 |
| DocPilot | Prometheus 采集、Alertmanager 转发，可选接入发布记录 | 通过监控专网接入，上游转发和 Go 路由按同一范围放行 |
| Windows | `OPSPILOT_MODE=workbench` 的 FastAPI、Vue 和独立工单库 | 通过两条 SSH 正向转发查询 Go 和 Prometheus，一条反向转发接收建单请求。独立工作台仅允许人工发起只读诊断 |

### DocPilot 单规则试接

DocPilot 已试接 `ContractServiceUnavailable`。本次验证从实际部署的 Alertmanager 注入一次标记过的合成触发及对应恢复。云端记录 1 个告警实例，工作台创建 1 张工单并成功回执。收到恢复通知后，告警变为 `resolved`，工单保留 `open`，等待人工核查。期间未触发诊断、修复或自动结案。

这次试接覆盖了从 Alertmanager 到工作台的交付链路。真实故障触发 Prometheus 规则、同规格主机容量及完整回退仍需分别验收。上面的双服务演练与 V1.2 性能数据均来自隔离环境。

### 部署与发布

- **首次安装**　按[隔离演练](deploy/cloud/README.md#从隔离冒烟开始)、[主机预检](deploy/cloud/README.md#ecs-预检)和[单规则接入](deploy/cloud/README.md#单规则接入)核对。工作台离线时只能确认云端就绪，重连后还要复核派发和工单。
- **追加服务**　从工作台导出路由，按[多服务路由](deploy/cloud/README.md#多服务路由)生成候选配置，保留原凭据。新模板将各路由令牌单独放在 `routes.env`。配置变更需要独立评审和重新冻结。
- **镜像发布**　[Checks](.github/workflows/checks.yml) 负责持续集成。[受控发布](.github/workflows/opspilot-release.yml) 手动触发，`bootstrap` 构建并审批首装镜像，主机安装单独执行。`upgrade` 只切换同配置的 Go 镜像。详见[发布与回退](deploy/cloud/README.md#受限发布与回退)。

## 本地完整运行

**从 V1.1 升级前请先备份控制库和工单库。** V1.2 会升级控制库到版本 3。关闭聚合仍保留新版库结构，回到旧制品需要恢复升级前的备份并核对增量。多接收器切换时先停写、统一配置，再恢复接入。详见 [V1.2 升级与回退手册][V1.2运行手册]。

先按用途选一条路径。通用启动器与已部署实例都可能使用 `tmp/opspilot-v1/`，并行开发时应分开运行目录、数据库和端口。

| 模式 | 工作台与 API | 告警接收器 | 启动入口 |
| --- | --- | --- | --- |
| 独立工作台 | 同源 `15175` | SSH 正向 `18092`，Prometheus `19094` | [工作台准备](deploy/cloud/README.md#ssh-与-windows-工作台) |
| 新建单机实例 | 同源 `15175` | `18092` | [scripts/opspilot.py](scripts/opspilot.py) |
| 已配置的 Windows 实例 | 同源 `5174` | `8091` | [ops.ps1](ops.ps1) 和登录任务，见[本机启停](README_LOCAL.md#常驻实例) |
| 前后端分离开发 | Vite `5174`，API 默认 `8003` | 另行配置 | [local_run.py](local_run.py) |

已经安装 DocPilot 独立工作台的 Windows 主机，可以直接运行以下只读命令。新检出的仓库不包含站点凭据或本机专用启动器。

```powershell
.\ops.ps1 status docpilot
.\ops.ps1 check docpilot
```

下方命令仅适用于单机实例。独立工作台与单机实例使用相同默认端口，并行时须调整端口和对应登记。单机从源码构建需要 Python 3.12、Go 1.26+、Node.js 和 PostgreSQL。先准备[运行手册][V1.0运行手册-常驻实例准备]里的数据库、身份、路由和环境变量。Redis 默认关闭。并发、批量写入与热点统计的配置见 [V1.1 运行手册][V1.1运行手册]。新建实例可使用以下命令，`OPSPILOT_HOME` 需指向独立目录。

使用服务清单时，先按[单机站点说明](deploy/profiles/README.md#单机站点)准备配置与凭据。假设站点目录为 `config/my-site/`，只给下方的 `check` 和 `up` 两条命令追加 `--profile config/my-site`。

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
- **版本验收**　[V1.1 记录][V1.1开发计划-6-交付记录]包含重复投递、跨服务派发、Redis 降级和回退演练。[V1.0 记录][V1.0开发计划]保留双服务演练、重启续派、备份恢复和一次真实模型人工复核。模型审阅通过仍需核对业务证据。
- **诊断质量**　2026 年 10 月的[冻结配对实验](evals/results/frozen-version-validation-20261018.json)中，v2 在 22 次运行中未出现最终结构、引用或审阅契约中断。另一次[跨案例评测](evals/results/rca-cross-case-scorecard-20261018.json)覆盖 8 个合成案例，每例重复 3 次，24 次中有 21 次根因内容被判正确。该结果采用非盲 AI 裁决，不能据此推算生产准确率。详见[评分口径与复现](examples/evaluation-guide.md)。

## 文档导航

V1.3 云端手册随当前分支维护，早期运行手册和验收记录指向已发布的历史版本。本地维护的文档与退役源码不随新检出分发。

| 主题 | 文档 |
| --- | --- |
| V1.3 云端部署 | [运行与回退](deploy/cloud/README.md) · [三容器配置](deploy/cloud/compose.yaml) · [发布门禁](deploy/cloud/release.py) · [隔离演练](scripts/rehearse_v13.py) |
| 部署与恢复 | [Windows 本地启动](README_LOCAL.md) · [基础部署与备份][V1.0运行手册] · [热点、限流与回退][V1.1运行手册] |
| 计划与验收 | [生产试点方案][AIOps生产试点实施方案] · [V1.0 双服务验收][V1.0开发计划] · [V1.1 告警风暴治理][V1.1开发计划] |
| V1.2 开发与验证 | [运行手册][V1.2运行手册] · [开发计划][V1.2开发计划] · [实施记录][V1.2实施记录] · [主会话复验][V1.2主会话验收记录] · [事件看板](monitoring/opspilot-v12.json) |
| 多会话协作 | [协作规范](AGENTS.md#多会话协作) · [A 阶段任务书][V1.2-A] · [A 阶段验收][V1.2-A验收记录] |
| 工程结构 | [架构与代码导览](examples/architecture.md) · [脚本导航](scripts/README.md) |
| 业务接入 | [多服务接入](deploy/profiles/README.md) · [本机配置索引](config/README.md) · [服务登记模板](examples/services.example.json) · [Grafana 与工单图表](front/agent_front/README.md#grafana-监控与工单观测图表) · [MCP 只读工具](examples/mcp-tools.md) |
| 诊断与知识 | [补充信息与关联诊断](examples/followup-diagnosis.md) · [手册与 pgvector](examples/runbook-rag.md) · [LangGraph 迁移](examples/langgraph-migration.md) |
| 结果复核 | [实验设计与复现](evals/results/rca-cross-case-validation-20261018.json) · [历史演示与验收记录](examples/current-v2.md) |

[本机部署配置](config/README.md)按站点放在 `config/` 下。`tmp/opspilot-v1/` 和 `tmp/opspilot-docpilot/` 保存各自的制品和运行数据，`output/` 存放原始报告，`logs/` 存放日志。本机配置、凭据和运行数据不随仓库分发。

[V1.0运行手册-先跑隔离验证]: https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.0运行手册.md#先跑隔离验证
[V1.2运行手册-1-重放一组告警]: https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.2运行手册.md#1-重放一组告警
[V1.2主会话验收记录]: https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/plans/OpsPilot-V1.2主会话验收记录.md
[V1.1运行手册]: https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.1运行手册.md
[V1.1开发计划]: https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/plans/OpsPilot-V1.1开发计划.md
[V1.0运行手册]: https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.0运行手册.md
[V1.1运行手册-1-先跑一次小规模对账]: https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.1运行手册.md#1-先跑一次小规模对账
[V1.1运行手册-2-分步启用]: https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.1运行手册.md#2-分步启用
[V1.2开发计划-63-性能与放行]: https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/plans/OpsPilot-V1.2开发计划.md#63-性能与放行
[V1.2运行手册-2-按场景验收]: https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.2运行手册.md#2-按场景验收
[V1.2运行手册]: https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.2运行手册.md
[V1.0运行手册-常驻实例准备]: https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.0运行手册.md#常驻实例准备
[V1.1开发计划-6-交付记录]: https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/plans/OpsPilot-V1.1开发计划.md#6-交付记录
[V1.0开发计划]: https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/plans/OpsPilot-V1.0开发计划.md
[AIOps生产试点实施方案]: https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/plans/AIOps生产试点实施方案.md
[V1.2开发计划]: https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/plans/OpsPilot-V1.2开发计划.md
[V1.2实施记录]: https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/plans/OpsPilot-V1.2实施记录.md
[V1.2-A]: https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/tasks/OpsPilot-V1.2-A.md
[V1.2-A验收记录]: https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/plans/OpsPilot-V1.2-A验收记录.md

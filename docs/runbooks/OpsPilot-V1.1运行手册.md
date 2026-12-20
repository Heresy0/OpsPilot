# OpsPilot V1.1 运行与验收手册

适用于单团队、一个 Python 调度实例和一个或多个 Go 接收器。基础身份、服务登记、路由、数据目录和双库备份沿用 [V1.0 运行手册](OpsPilot-V1.0运行手册.md)。[开发计划和实测记录](../plans/OpsPilot-V1.1开发计划.md)给出目标、负载和已知限制。

## 1. 先跑一次小规模对账

从仓库根目录使用 Python 3.12、Go 1.26 以上、Node.js 20.19+ 或 22.12+ 和已运行的 Docker。Python 依赖见 [requirements.txt](../../requirements.txt)，Go 依赖由 [go.mod](../../control/go.mod) 固定。热点演练使用本地镜像 `postgres:16-alpine` 和 `redis:8.2.10-alpine`。脚本使用 `--pull never`，开始前先用 `docker image inspect` 核对镜像。

```powershell
npm.cmd --prefix front/agent_front ci
npm.cmd --prefix front/agent_front run build
.\.venv\Scripts\python.exe scripts/rehearse_v11.py --scenario smoke --seed 42 --workers 4 --batch-write
```

找到控制台打印的 `output/opspilot-v11-<时间>-<随机值>/summary.json`。小样例按种子 42 发送 100 条通知，预期 10 个实例、10 张工单、10 条 `NOT_AUTHORIZED`、0 个对账差异。`outcome` 为 `passed` 才表示该次脚本检查通过。`performance_missed` 表示至少一轮性能目标未满足，`failed` 表示有请求或完整性检查失败，`blocked` 表示流程未执行完。

脚本检查 Docker 上下文，只使用本机引擎、随机回环端口、一次性凭据、独立 `*_test` 数据库和测试路由。两个路由分别由 alice 和 bob 持有。默认禁用自动诊断，使用离线模型。测试不接收外部 URL、DSN 或业务令牌。离线快照只重放同步程序的选择和恢复逻辑，不连接东京。热点评测不需要启动或停止已有实例。

## 2. 分步启用

现有控制表和工单表无需升级。本版的代码回退、开关回退、正式部署是三个独立操作。以下配置只用于已隔离的测试实例，示例配额不代表线上容量。

| 环境变量 | 取值与默认行为 | 使用位置 |
| --- | --- | --- |
| `OPSPILOT_ALERT_BATCH_WRITE` | 默认 `false`，`true` 对多条使用同事务 pgx.Batch，单条以一条 SQL 原子写入告警和任务 | Go |
| `OPSPILOT_DISPATCH_WORKERS` | 不设时每路由串行派发，显式设置 1～64 启用共享池 | Go |
| `OPSPILOT_DISPATCH_PER_ROUTE` | 默认单路由可用全部槽位，多路由最多用全局数减一，至少 1。显式设置需在 1 与全局数之间 | Go |
| `OPSPILOT_HOTSPOT_MODE` | `off` 不访问 Redis，`observe` 记录预计限流，`enforce` 实际限流 | Go |
| `OPSPILOT_REDIS_URL` | 启用统计时提供带主机的 `redis://` 或 `rediss://`，禁止查询串与片段 | Go |
| `OPSPILOT_REDIS_NAMESPACE` | 开启统计时必填，1～80 位字母、数字、下划线或短横线。共享同一安装的接收器使用相同值 | Go |
| `OPSPILOT_DISPATCH_RATE` | 常规配额，默认每秒 120 次 | Go |
| `OPSPILOT_DISPATCH_STORM_RATE` | 风暴配额，默认每秒 40 次 | Go |
| `OPSPILOT_DISPATCH_BURST` | 共享桶容量默认 12，实际取此值与当前每秒速率的较小值 | Go |
| `OPSPILOT_DISPATCH_LOCAL_RATE` | 统计不全或 Redis 异常时每进程、每服务默认每秒 20 次，不累积突发额度 | Go |
| `OPSPILOT_SERVICE_MAX_AUTO_PENDING` | 默认不设或 0 关闭，上限为 `OPSPILOT_MAX_PENDING`。按租户、服务、环境统计 `waiting` 和 `leased` 的自动任务 | Python |

四个速率和容量参数均为 1～10000 的整数，要求本机配额 ≤ 风暴配额 ≤ 常规配额。使用登记了租户、归属和告警来源的 `OPSPILOT_ROUTES_FILE`，每路由最多 64 个登记规则。Redis 凭据只通过服务端环境或密钥管理注入，禁止写入仓库、前端、看板或报告。

1. 先以默认配置验证旧路径。再单独启用批量写入，核对接收延迟和两库差异。
2. 启用共享池，从 2 个 Worker 开始。对照 4 个 Worker 时同时检查队列锁等待、派发错误和冷服务建单时延。需要预留冷服务槽位时保持路由默认上限。
3. 先设 `observe`，使用独立 Redis 观察最近一分钟内的通知、派发和积压。观察模式使用独立的模拟令牌桶，不消耗正式许可。
4. 校准普通、风暴和降级速率后再设 `enforce`。跨进程共享速率依赖相同的 Redis、命名空间、租户、环境和服务。降级时各进程单独限速，部署多个接收器时需预留总量。
5. 按需限制单服务自动排队。碰到上限时仍然建单，队列写入 `SERVICE_AUTO_QUEUE_FULL`，预留预算为 0。人工请求仍受权限和原全局上限约束。

```powershell
# 为独立测试实例设置进程环境，Redis URL 由服务端注入
$env:OPSPILOT_ALERT_BATCH_WRITE = 'true'
$env:OPSPILOT_DISPATCH_WORKERS = '4'
$env:OPSPILOT_HOTSPOT_MODE = 'observe'
$env:OPSPILOT_REDIS_NAMESPACE = 'qa-team-a'
$env:OPSPILOT_SERVICE_MAX_AUTO_PENDING = '10'
.\.venv\Scripts\python.exe scripts/opspilot.py check
```

`check` 只检查配置和前置条件。变更开关须重启对应进程。启动前确认 `OPSPILOT_HOME`、两个 DSN、服务文件和端口属于本次实例。若 `tmp/opspilot-v1/enabled` 存在，先看 [常驻实例](../../README_LOCAL.md#常驻实例) 的状态，保留 5174、8091 和该实例的数据库。

## 3. 值班员怎样读热点

进入“告警中心”，选择服务与环境。摘要取最近 12 个已结束的 UTC 五秒桶，界面按浏览器时区显示窗口和采样时间。当页面可见时约每 5 秒刷新，异常会重试。切换服务清除原查询和游标。点击某条规则后，下面的历史列表跨页筛选该规则，仍可按恢复和派发状态继续过滤。

- **触发通知**含重投。**新增派发**只数已提交的新增任务。**恢复通知**不会自动结案。三个数都按接收时间计算。历史列表按触发时间排序，包含窗口外的实例。
- **积压采样**是上次采样时等待派发和正在派发的任务数。服务端每 5 秒采样，页面还有刷新间隔。停发后以数据库任务状态及对应工单为准。缺少完整采样时界面显示 `—`。
- 触发 100 次进入告警增多，500 次进入告警风暴。只有积压连续两次增长才收紧风暴配额。积压归零或退出风暴后解除收紧。连续三次低于当前等级下界的 80% 才降一级。
- **状态未知**可能由首次启动、心跳缺失、已知计数损失、积压采样失败或 Redis 断连引起。看 `quality` 和时间。`warming` 与 `incomplete` 的数字仅是部分统计，`degraded` 时回到持久化告警列表核实。`off` 保留旧列表和本页告警组，点击“刷新告警”可重新检查开关。
- **完整窗口**表示这 12 个时间桶都通过了心跳和采样检查。多个接收器共用路由心跳，一个进程在刷新前退出时，其他进程仍可能正常上报。排查漏单时，用 PostgreSQL 中的告警实例、派发 ID 和工单逐一对账。
- 同一告警先触发后恢复仍保留原派发。恢复先到的实例不会补建工单。只有派发收到一致的 `incident_id` 后才显示“打开工单”。诊断准入、人工重试、审批、执行前检查与恢复核验不使用热点缓存。

工作台以操作员身份请求 `GET /api/v1/alert-hotspots?service=worker&environment=staging`。FastAPI 从登记取得来源和读取凭据，调用 Go 的 `GET /internal/v1/alert-hotspots`。规则筛选用 `GET /api/v1/alerts?service=worker&environment=staging&rule=WorkerDown`。Go 和 Python 都校验登记规则。只允许成功窗口在相同权限范围内复用至多 1 秒。

## 4. 监控与处置

从 Go 和 Python 各自受保护的 `/metrics` 抓取指标。Go 使用路由告警读凭据，Python 使用有权限的工作台凭据。抓取端分别配置凭据文件，按安装打标签。将 [Grafana JSON](../../monitoring/opspilot-v11.json) 导入已有 Grafana，选择 Prometheus 数据源，再按[工作台监控说明](../../front/agent_front/README.md#grafana-监控与工单观测图表)设置入口。多实例抓取共享数据库时，库中积压使用 `max`，进程独立的计数增量使用 `sum`。

| 排查问题 | PromQL |
| --- | --- |
| 每秒接收的匹配条目 | `sum(rate(opspilot_alerts_accepted_total[1m]))` |
| 接收 P95，单位秒 | `histogram_quantile(0.95, sum by (le) (rate(opspilot_intake_seconds_bucket[1m])))` |
| HTTP 批量分布 | `histogram_quantile(0.95, sum by (le) (rate(opspilot_intake_batch_entries_bucket[1m])))` |
| 每秒新建与完成的派发 | `sum(rate(opspilot_dispatch_created_total[1m]))` 与 `sum(rate(opspilot_dispatch_completed_total[1m]))` |
| 最老未完成任务 | `max(opspilot_oldest_dispatch_seconds)` |
| 连接与锁 | `sum(rate(opspilot_db_pool_wait_seconds_total[1m]))`、`max(opspilot_db_waiting_locks)` |
| 自动队列准入锁平均耗时，含数据库往返 | `sum(rate(opspilot_queue_lock_seconds_total[1m])) / sum(rate(opspilot_queue_lock_requests_total[1m]))` |
| 热点降级与不确定计数 | `max(opspilot_hotspot_degraded)`、`sum(increase(opspilot_hotspot_dropped_total[5m]))` |
| 预期限流和实际限流 | `sum(rate(opspilot_dispatch_would_limit_total[1m]))` 与 `sum(rate(opspilot_dispatch_limited_total[1m]))` |
| Redis 时间早于桶内上次补充时间的申请次数 | `sum(increase(opspilot_dispatch_clock_regressions_total[5m]))` |

先看 `/readyz`。PostgreSQL 不可用时返回 503，未确认请求按原实例身份重投。Redis 异常时服务仍可接收，`hotspots` 标为 `degraded` 或 `warming`。超时后不盲目重放计数，`opspilot_hotspot_dropped_total` 包含写入结果未知的条目。已提交的告警仍以 PostgreSQL 为准。

Redis 时钟向后校正时，令牌桶保留小数余额和上次补充时间，直到时间追平才继续补充。`opspilot_dispatch_clock_regressions_total` 按受影响的申请计数，一次校时可以影响多次申请。排查冷服务等待时同时核对宿主机和虚拟机时钟、该指标、当前额度和数据库积压。避免清空整个令牌桶来消除等待。

Windows 上若出现 `status.json` 或 `relay.json` 访问冲突，先检查心跳时间和进程状态。当前代码在读取或原子替换文件被短暂拒绝时累计等待最多 630 ms。若持续拒绝，核对目录权限、文件占用和守护进程日志。不要把读失败当成服务已停，也不要手动删除状态文件或重放告警。

本机隔离测试每秒 20 条的冷服务在默认容量 12 下曾等待超过 2 秒，增大到 80 的三轮实际限流对照中，最长交付间隔约 73 ms。容量 80 只是本机校准点，线上应按接收器数量、下游承载、冷服务最长等待和热点排空时间复测。详见 [S6 实测](../plans/OpsPilot-V1.1开发计划.md#s6-冷服务隔离)。

派发使用 45 秒租约和原始任务 ID。重启时允许旧租约自然过期。收到永久拒绝后先查原始失败原因和工单，再从工作台填原因重试。工单 ID 冲突、修复回执未知均需人工核实。监控样本缺失、过期、多值、来源不新鲜或仅部分检查可用时，写入前阻断并记下原因。

## 5. 回退

1. 记下两个数据库、活动构建、配置版本和当前积压。先停止接收器新认领，等待在途请求结束或租约过期。按 [V1.0 手册](OpsPilot-V1.0运行手册.md) 备份双库和服务登记。
2. 仅 Redis 故障时先检查本机保守速率下积压能否回落。切到 `observe` 会停止实际限流。切到 `off` 会停止 Redis 访问。切换前确认下游有余量承接积压。
3. 取消 `OPSPILOT_DISPATCH_WORKERS` 和 `OPSPILOT_DISPATCH_PER_ROUTE`，将 `OPSPILOT_ALERT_BATCH_WRITE` 设为 `false`，仅回退 Go 开关时可保留服务级排队限制。重启后恢复每路由串行派发，旧的任务和审计记录继续可查。
4. 核对原派发 ID、两库计数、最老待派发时间、永久失败和真实调用账本。无需清空 Redis，统计键自动过期。若回退到 V1.0，先取消 `OPSPILOT_SERVICE_MAX_AUTO_PENDING` 或将它设为 `0`。旧制品不支持这一限制，新启动脚本会拒绝带非零上限的旧制品。用当前启动脚本执行 `check` 验证选中的版本。旧版未补齐症状检查前，停用真实写入权限。

## 6. 重放整套验收

先完成第 1 节的小样例。以下命令各自使用独立的容器、端口和路径。比较性能时按顺序执行，保持电源策略、机器负载和镜像一致。每次以进程退出码和本轮 `summary.json` 为准，默认种子为 42。三轮稳态含六个五分钟窗口，预热、排空和建库另计。

```powershell
$python = '.\.venv\Scripts\python.exe'
$lab = 'scripts/rehearse_v11.py'

# V1.0 串行基线，分别使用延迟 5 ms 的模拟回执和真实隔离工单库
& $python $lab --scenario mixed --baseline --mock-ms 5 --rounds 3
& $python $lab --scenario mixed --baseline --rounds 3
& $python $lab --scenario relay --workers 4 --batch-write --rounds 3

# V1.1 逐条、批写、1 / 2 / 4 个 Worker，每组相同输入
& $python $lab --scenario compare --rounds 3
& $python $lab --scenario compare --mock-ms 5 --rounds 3

# S1～S3 每轮四组突发和两组稳态
& $python $lab --scenario storm --workers 4 --batch-write --rounds 3
& $python $lab --scenario unique --events 10000 --batch 1 --rate 1000 --workers 4 --rounds 3
& $python $lab --scenario steady --workers 4 --batch-write --rounds 3

# S4、S5 只中断本轮的接收器、应答和数据库，再切回串行
& $python $lab --scenario recovery --workers 4 --batch-write --rounds 3

# 在同一对隔离数据库上启动 V1.0、升级到 V1.1、退回 V1.0
& $python $lab --scenario rollback --workers 4 --batch-write --rounds 3

# S6 同一轮先单跑 checkout，再交错 90% Worker 和 10% checkout
& $python $lab --scenario fair --events 3000 --rate 200 --workers 4 --batch-write --mode observe --rounds 3
& $python $lab --scenario fair --events 3000 --rate 200 --workers 4 --batch-write --mode enforce --rounds 3

# 对照 Docker 校时造成的短暂停补。保持流量、速率和并发不变，仅调整突发容量
& $python $lab --scenario fair --events 3000 --rate 200 --workers 4 --batch-write --mode observe --burst 80 --rounds 3
& $python $lab --scenario fair --events 3000 --rate 200 --workers 4 --batch-write --mode enforce --burst 80 --rounds 3

# S7、S8 两个接收器共享 Redis，含冷启动、暂停、恢复和完整窗口重建
& $python $lab --scenario hotspots --workers 4 --batch-write --mode enforce --rounds 3

# S9 让一个自动任务持有租约，核对排队上限、过期、预算与恢复
& $python $lab --scenario admission --batch-write --rounds 3

# 兼容性回归，保持离线适配器
& $python scripts/rehearse_v1.py --checks
```

- `--baseline` 从 Git 对象 `9aaee1d` 读取 Go 和 Python 源码，在临时目录构建。浅克隆须包含该提交。`--mock-ms` 只核对派发回执，不能据此声称已建单。
- `rollback` 构建两版后端。先用当前启动脚本独立校验两版制品、越界队列配置和旧版不支持的上限。切换服务时先停接收器，再停止工单端。每个方向各交接一条明确拒绝的派发，通过原接口填原因重试。检查同一 ID、审计和权限。该演练不启动真实诊断，未覆盖在运行中的 Agent 跨版本恢复。
- `relay` 将四份合成快照提供给原同步逻辑，再向本轮 Go 逐条发送。模拟时点为 0、15、30、45 秒，实际运行跳过轮询等待。100 个活动实例依次得到 100、0、0、100 次发送。两个快照之间短暂出现又消失的告警仍可能漏采。
- `compare` 的活动路由可用全部 Worker，用于测并发收益。普通 `--workers 4` 在两条路由下每条最多 3 个在途。`--scenario unique --batch 1 --events 10000 --rate 1000` 可单测逐请求突发。`--profile` 在隔离 PostgreSQL 启用慢查询计划采样，会增加开销。
- `steady` 固定每秒 100 条，每批 20 条。`storm` 固定每秒 1,000 条，默认每组 10,000 条。`fair` 使用单条请求，冷服务单跑时自动把总条数和速率各除以 10。`--burst` 仅覆盖启用 Redis 的流量实验，修改后记录容量并重跑成对对照。
- `hotspots` 使用本轮 Redis 的 DB 15 做 Lua 与计数测试，业务模拟使用 DB 0。该场景把常规、风暴、本机和突发参数分别设为 40、12、4、6，便于观察切换。`admission` 采用全局 3 和单服务 2，独立验证 PostgreSQL 约束。

### 浏览器与看板

`ui` 使用临时无头浏览器上下文，不复用个人配置。在额外目录安装 Playwright 可保持项目运行依赖不变。Windows 优先使用已安装的 Chrome 或 Edge，缺少浏览器时按 Playwright 的提示安装 Chromium。

```powershell
.\.venv\Scripts\python.exe -m pip install --target output/v11-ui playwright==1.66.1
$oldPythonPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = (Resolve-Path -LiteralPath 'output/v11-ui').Path
    .\.venv\Scripts\python.exe scripts/rehearse_v11.py --scenario ui --workers 4 --batch-write --mode observe --rounds 3
} finally {
    $env:PYTHONPATH = $oldPythonPath
}
.\.venv\Scripts\python.exe scripts/rehearse_v11.py --scenario dashboard --workers 4 --batch-write --mode observe --rounds 3
```

`dashboard` 还需要本地镜像 `prom/prometheus:v3.14.0`、`grafana/grafana:13.2.3`，容器须能通过 `host.docker.internal` 回访测试端口。它会验证匿名访问被拒绝，使用临时凭据抓取两端指标，把仓库 JSON 导入本轮 Grafana，检查绑定和每条 PromQL 的结果。不会修改现有看板。

### 如何读报告

| 文件或字段 | 判读 |
| --- | --- |
| `summary.json` | 含环境、原始参数、构建指纹和逐轮结果。`summary` 汇总中位数与最差值。`workbench_source_changed` 表示测试过程中源码改变，需要用稳定版本复测 |
| `input.json`、`expected.json`、`links.json`、`diff.json` | 负载测试按实例身份计算应有集合，连接告警、任务和工单。正常时差异为 `{}`。只读首页无法证明完整性 |
| `requests.json` | 每行依次为输入序号、启动偏移秒、发压迟到毫秒、请求耗时毫秒、状态和条目数。`offered_per_s` 为发出速率，`accepted_per_s` 和 `http_qps` 只计确认成功的条目与请求 |
| `receiver_ms`、`client_lag_ms` | 前者为成功应答耗时，后者为发压端调度偏差。实际发送速率偏离设定值超过 5% 则该轮无效。先看错误，再看百分位 |
| `commits.json`、`commit_ms` | 测试库临时触发器在工单提交后发送通知。每行包含任务 ID、首发偏移秒、收到通知偏移秒。发压和接收通知使用同一单调时钟，包含通知传输与监听线程调度。缺少样本时 `timing_complete=false` |
| `database_commit_ms`、`dispatch_ms` | 取数据库记录的接收时间至工单提交、派发状态更新。容器校时会影响读数，两项仅作旁证 |
| `tickets_per_s`、`drain_s` | 真实提交数除以首发至最后提交通知的时间。重投组可能提前收齐工单。排空从最后一次发出请求至确认队列无待处理项，包含查询和轮询开销 |
| `mock_per_s`、`receipts.json` | 延迟回执实验用相同单调时钟记录首发至每个 ID 首次生成回执的耗时。吞吐按不同 ID 数除以最后一项耗时计算。工单数保持为 0 |
| `cold_by_third`、`cold_p95_ratio` | 看发压前中后各段的冷服务交付数，再看同一轮混合与单跑的 P95 比值。单进程限流另核对 `excess_permits` |
| `timeline.json`、`before-retry.json`、`*.prom` | 按场景保存降级与重启时间线、重投前差异和指标。先核对未确认的原始请求，重投沿用同一个身份，首次错误保留 |
| `counter_mismatches` | V1.1 正常负载下还要交叉核对 HTTP 请求数、已收条目、新任务、派发尝试和完成计数。请求数包含 3 次空批次预热，条目数不含预热 |
| `slow-plans.json`、`slow-readiness-plans.json` | 启用 `--profile` 后从本轮数据库日志提取超过 100 ms 的认领和就绪查询计划，分别最多 20 个。`claim-plan.json` 是排空期间观察到慢查询后额外采集的估计计划 |

报告和截图只保存在本机。正常退出按本轮容器 ID 和临时目录清理。异常强杀后先用 `docker ps -a --filter label=opspilot.qa=v11` 核对创建时间、端口与正在执行的其他轮次，只处理确认属于中断轮次的资源。不要批量清库或停止其他项目。

## 7. 离线复核归档

保留一轮演练的完整目录，包括 JSON 明细。使用[复核脚本](../../scripts/v11_report.py)传入目录名中 `opspilot-v11-` 之后的编号。下面直接选取本机最后完成的一个正常负载场景，也可在命令末尾给出多个编号。该命令只读本机归档，不会创建容器、联网或调用模型。

```powershell
$run = Get-ChildItem -LiteralPath output -Directory -Filter 'opspilot-v11-*' |
    Sort-Object Name -Descending |
    Where-Object {
        $summary = Join-Path $_.FullName 'summary.json'
        if (Test-Path -LiteralPath $summary) {
            $r = Get-Content -LiteralPath $summary -Raw -Encoding utf8 | ConvertFrom-Json
            $r.outcome -in 'passed','performance_missed' -and $r.args.scenario -in 'storm','steady','fair','compare'
        }
    } | Select-Object -First 1
if ($run) {
    .\.venv\Scripts\python.exe scripts/v11_report.py ($run.Name -replace '^opspilot-v11-','')
}
```

- 支持 `smoke`、`repeat`、`mixed`、`unique`、`storm`、`steady`、`fair` 和 `compare`。故障、权限、回退、看板与浏览器演练请看各自的检查结果和时间线。
- 从原种子再生成输入，核对预期集合、每次响应、实发速率、延迟分布、派发 ID、提交通知或模拟回执和各轮摘要。跨报告比较相同批量时检查 `inputs` 的 SHA-256 是否一致。差异或未达目标返回非零退出码。
- `over_1s` 来自发压端单调时钟，记录建单超过 1 秒的数量。按首次发出时间排列各实例，若相邻实例的控制库接收时间向后跳变超过 1 秒，`db_time_drop_batches` 记录跳变前的发送批次个数，`over_1s_before_db_time_drop` 记录其中慢单数。同批实例按接收时间排序。结合平台指标、系统校时和队列积压进一步确认原因。
- 脚本只复算存档内部的一致性。权限与工单正文在演练期间通过实际接口和数据库核对。复核不会重新访问已清理的数据库，也不能证明存档从未被改写。

## 8. Windows 站点配置

适用于已有 [OpsPilot 登录任务与本机站点](../../README_LOCAL.md#常驻实例) 的主机。`scripts/opspilot_site.py` 会先清理进程继承的 `OPSPILOT_*` 环境变量。它从受限的 `tmp/opspilot-v1/` 目录读取站点设置。第 2 节的通用环境变量示例仅用于独立实例。

### 首次初始化专用 Redis

已正常运行的站点只需用 `docker compose -f docker-compose.observer.yml ps` 查询状态。下列命令适用于尚未初始化观察凭据的 Windows 安装。先确认运行目录仅管理员、SYSTEM 和当前安装用户可读，端口 16379 空闲，Docker 上下文指向本机。

```powershell
docker image inspect redis:8.2.10-alpine --format '{{.Id}}'
.\.venv\Scripts\python.exe scripts/opspilot_site.py init-observer
docker compose -f docker-compose.observer.yml up -d --pull never --no-recreate --wait redis
```

`init-observer` 在站点下新建 `redis/`，生成独立凭据和 ACL。目录已存在时不会覆盖。容器只使用对应的两个只读文件。凭据、连接串、站点配置和备份均留在受限目录。若文件缺失，先核实备份和当前容器的挂载，避免在运行中替换凭据。

[观察容器](../../docker-compose.observer.yml) 使用 `127.0.0.1:16379`、`unless-stopped` 重启策略、128 MiB Redis 内存上限和 256 MiB 容器上限。数据目录在内存中，快照和 AOF 均关闭。重启后重新收集时间桶。Redis 不保存工单、告警实例和诊断预算。该账号只能访问统计键和 `sopilot-local` 命名空间下以 `:observe` 结尾的模拟配额键。

### 绑定制品

下列内容是 `tmp/opspilot-v1/v11.local.json` 的格式示例。用已验证候选包在 `release.json` 中的 `active` 值替换占位符。文件不含凭据。

```json
{
  "release": "<已验证的制品目录名>",
  "mode": "observe",
  "workers": 2,
  "batch_write": true
}
```

- `mode` 支持 `observe` 和 `off`。站点没有开启实际限流。若后续要使用 `enforce`，需要另行校准参数、配置真实配额键的访问权限并修改站点入口。单独更改终端环境变量不会生效。
- `workers` 为 1 至 64 的整数。设为 `null` 可恢复按路由串行派发。`batch_write` 为布尔值。未找到站点配置或制品名不匹配时，使用关闭热点和批写、按路由串行派发的默认值。
- 停服切换前检查在途派发、诊断、审批和模型账本，并验证两库备份。升级或回退后先执行 `.\.venv\Scripts\python.exe scripts/opspilot_site.py check`。确认当前指针和站点开关，再从现有 Windows 登录任务启动。避免同时启动第二份 Python 工单端。

### 启动后检查

1. `Get-ScheduledTask -TaskName 'OpsPilot Local Startup'` 应为 `Running`。运行 `.\.venv\Scripts\python.exe scripts/opspilot_site.py status`，确认守护进程和同步进程都是 `ready`，最近成功时间持续更新。
2. [工作台](http://127.0.0.1:5174/readyz) 和 [接收器](http://127.0.0.1:8091/readyz) 都应返回就绪。首次启动或 Redis 恢复后，等待约 60～75 秒收齐窗口，再检查 `hotspots=ready`。
3. 使用已有运维身份进入[告警中心](http://127.0.0.1:5174/#/alerts)。核对服务、环境、“仅观察”和采样时间。受保护的指标 `opspilot_dispatch_limited_total` 应维持为 0。`opspilot_dispatch_would_limit_total` 是模拟结果。
4. Redis 短暂断连时，以告警列表和 PostgreSQL 两库为准。检查 Docker 健康、端口、ACL 和计数丢弃指标。若容器此前被手动停止，核实原因后运行 `docker compose -f docker-compose.observer.yml start redis`。恢复后等待新的完整窗口。

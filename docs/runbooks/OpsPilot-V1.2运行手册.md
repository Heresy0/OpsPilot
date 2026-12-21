# OpsPilot V1.2 运行手册

[项目首页](../../README.md) · [开发计划与验收矩阵](../plans/OpsPilot-V1.2开发计划.md#6-验收) · [隔离实测](../plans/OpsPilot-V1.2实施记录.md) · [V1.1 热点与派发](OpsPilot-V1.1运行手册.md)

本页针对 V1.2 源码。事件聚合默认关闭，自动联合诊断需要单独授权。先做本地隔离演练，再决定是否安排维护窗口。这里的演练不会读取常驻站点配置、访问东京、调用真实模型或执行修复。

## 1. 重放一组告警

在仓库根目录执行。需要 Python 3.12 和 [项目依赖](../../requirements.txt)、Go 1.26+、Node.js 和可用的前端构建。默认使用本机 Docker 已有的 `postgres:16-alpine`，T09 另需 `redis:8.2.10-alpine`，脚本不拉取镜像。默认在随机回环端口启动临时进程，每组使用不同的 `*_test` 数据库。没有连接外部实例的参数。

```powershell
$env:PYTHONPATH = (Resolve-Path -LiteralPath 'app').Path
$env:PYTHONUTF8 = '1'
npm.cmd --prefix front/agent_front ci
npm.cmd --prefix front/agent_front run build
.\.venv\Scripts\python.exe scripts/rehearse_v12.py --scenario smoke --seed 42
```

`npm ci` 会重建当前前端项目的依赖目录。已有同一锁文件对应的依赖时可以直接构建。默认样例将第一个实例投递 21 次，再投递另一条规则的第二个实例，最后分别恢复。检查新建的 `output/opspilot-v12-<时间>-<随机值>/summary.json`。

| 字段 | 预期 |
| --- | --- |
| `outcome` | `passed` |
| `checks.smoke.firing` 与 `recoveries` | 22 条触发、2 条恢复 |
| `instances`、`members`、`events` | 2 个实例、2 个成员、1 个事件 |
| `jobs`、`confirmed`、`runs` | 1 个派发、1 张已确认工单、0 次自动运行 |
| `differences` | `{}`，监控已恢复，工单仍待人工核查 |

如需本机 PostgreSQL，给同一命令追加 `--pg-bin <工具目录>`，其中必须有同一版本的 `initdb`、`pg_ctl`、`postgres`。使用支持提交时间戳的 PostgreSQL 16。脚本在 `tmp/` 中初始化自己的临时密码和数据目录，结束后停止进程。T09 可以同时提供 `--redis-server <redis-server可执行文件>`，只用随机回环端口和 15 号库。未同时提供两个参数时 T09 使用临时 Docker 容器。只指定可信的本地程序，禁止指向常驻数据目录或传入实际服务地址。

## 2. 按场景验收

固定种子 42，保留 Git 对象 `db0ca112409ea32991862ac6ad0dc0e4853f1bc8`。T01、T03、T12 和性能对照用 `git archive` 在临时目录构建两端的 V1.1 程序，不切换当前工作树。T11 需要独立的 Playwright Python 依赖和本机 Chrome、Edge 或已安装的 Playwright Chromium。使用新浏览器上下文并限制页面请求到本轮工作台。

```powershell
.\.venv\Scripts\python.exe -m unittest tests.tools.test_v12_replay -v
node --test front/agent_front/scripts/check-v12-contracts.mjs
.\.venv\Scripts\python.exe scripts/rehearse_v12.py --scenario T03 --seed 42
.\.venv\Scripts\python.exe scripts/rehearse_v12.py --scenario functional --seed 42
.\.venv\Scripts\python.exe scripts/rehearse_v12.py --scenario performance --seed 42
```

`--scenario functional` 按 T01～T12 顺序执行，`--scenario all` 再接三轮性能对照。单个编号按需复测。演练只使用临时登记的 worker 和 checkout，T04 另外构造同名服务的隔离边界。在测试数据中 `production` 仅表示一条合成的路由标签。

| 场景 | 要核对的证据 |
| --- | --- |
| T01 | 空库、迁移回滚、控制库 1/2 和工单库 5/6 升级。旧任务续派，同一已结案工单可读，关闭聚合后 100 条通知对应 10 张单 |
| T02 | 同一触发 10,000 次、相差 1 ns、先恢复再触发，3 个实例仅 2 个成员 |
| T03 | 100 轮逐轮确认恢复，三组输入摘要相同。比较 1,000 个不同实例和 1,000 条恢复对应的成员集合与实收工单 |
| T04 | 租户、属主、服务、环境、来源、版本及不同策略隔离。故意交换两个成员后各指出 2 处误合并与错误拆分 |
| T05 | 严重等级、升级、仅记录、人工、阈值和自然到期。`expiry_lag_s` 从控制库截止时刻算起，目标在 0～5 秒 |
| T06 | 源时间恰好等于窗口和超过 1 ns、接收窗口边界、策略升版、停止聚合与恢复后复发 |
| T07 | 两个接收器、32 个并发请求、操作重试、到期与自动派发竞争。另跑同一个已过期事件上的竞争专项和两种冷启动顺序的混合开关验证。核对 `T07-off-first` 与 `T07-active-first` 下的时间线及两库差异 |
| T08 | 延迟约束在提交时失败、丢回执、永久拒绝后从普通成员重试、终止接收器后自然回收租约 |
| T09 | `off`、`observe`、断连后重连及 `enforce`。完整窗口需约 1 分钟，场景会等待多次。核对无触发时间桶和独立派发计数 |
| T10 | 25 个成员中的活动和恢复信号、20 条引用、5 条省略、重复发起、后续成员、关联范围保护、检查点与授权变化专项 |
| T11 | `browser.json`、桌面和手机截图、权限、超时、冲突、丢回执和监控恢复后的人工核查 |
| T12 | 旧版和切换前两个停写点，备份摘要、实际还原时间、原 ID、未知回执、到期兜底及增量清单 |

还要复跑原入口。已有 V1.1 报告继续用 [v11_report.py](../../scripts/v11_report.py) 复核。

```powershell
.\.venv\Scripts\python.exe scripts/rehearse_v11.py --scenario smoke --seed 42 --batch-write --workers 2 --mode observe
```

### 看懂一次对照

- `manifest.json` 记录启动时的 Git 提交和文件字节摘要。`build.json` 记录工具版本和接收器摘要，`starts.json` 按次保存各接收器启动时的登记范围、策略和开关。`config.json` 记录模式、并发、批写、引擎、种子及离线适配器。工作树尚未提交时应同时核对摘要和阶段提交文件清单。
- `input.json` 是本次投递的路由名和告警条目。`expected.json` 是生成器单独保存的真值。演练程序不把组标签写到告警正文。摘要按键排序、紧凑 JSON 计算。`links.json` 的 `members` 依次保存实例键、可空事件 ID、实例 ID。按 `jobs` 的前两列派发 ID 和触发实例 ID 核对 `tickets`、`anchors` 中解析的工单身份与时间、指纹，以及 `links` 中的回执关联。`diff.json` 列出各类差异。失败或中断先看 `summary.json` 与该场景日志。
- `timeline.json`、浏览器记录和测试日志用于还原故障。`rounds.json` 保留每次尝试。`requests.json` 逐次保留发出偏差、响应时长、HTTP 结果和条目数。`backlog.json` 每 200 ms 采样待派发、租约中和锁等待，短峰值可能落在采样间隔之间。
- 性能轮的 `latency.json` 同时记录发送端单调时钟和数据库时间。`send_to_commit_ms` 从首次触发发出到工单提交后收到通知，包含通知耗时。首报到决策、决策到提交、首报到提交由两库时间戳计算，阈值等待计入首报到决策。`drain_s` 从最后一次发出算起。数据库时钟回拨另计。
- 性能轮排空后另存 `stages.json`。仅对本矩阵中不重复的新触发，按任务锚点的告警行、工单行和已完成任务行的 `xmin` 查询两库事务提交时间。按服务查看 `stages_ms` 里的 `decision_to_control`、`control_to_incident` 和 `incident_to_receipt`。缺少时间戳时看 `missing_stage_times`。出现错误重发或实例后续更新时，告警行可能已是后一次提交，应回查明细。此测量不适用于一般事件的升级和恢复历史。
- `peak_in_flight` 按各次发送与响应时间重建最大在途数。接近 256 时同时看发生端调度偏差 `client_lag_ms`、各服务响应及数据库提交分段。HTTP 请求使用发送端单调时钟，事务使用同一临时数据库集群的时钟，二者不可直接相减。分段结果只用于定位，建单验收仍以发送到收到提交通知为准。
- 性能主对照启用批写，4 个派发 Worker，单路由最多 3 个，连接池 16，Redis 关闭。按轮轮换 V1.1、关闭聚合、开启聚合的执行顺序。`--profile burst` 复测批量 20 条及单条请求两种突发，`steady` 复测 5 分钟独立告警，`fair` 配对冷服务单跑与混跑。`--rounds 1` 仅用于排查。
- 正式结果每组取 3 个有效轮次，低于 98% 的发送速率保留后重跑。首次错误和重发前差异单列，无效轮次上的交付错误仍计入正确性。重试成功也不能抵消首次错误。停发后 10 分钟未排空、遗漏、重复或越权均不通过正确性验收。对账通过但性能超标时为 `performance_missed`，仍需保留最慢轮次和具体差值。
- 事件压缩率按 `1 − 事件数 / 进入聚合的不同触发实例数` 计算。建单减少率按 `1 − V1.2 实收单数 / 同输入 V1.1 实收单数` 计算。分母为零显示无样本。误合并与错误拆分需独立标注，同服务同时间的关联不能证明同一根因。

本地 `output/`、临时日志、原始报文、凭据和备份不提交。仓库内只保存脱敏汇总和复测方法。

## 3. 登记与建单策略

沿用 [V1.0 服务与身份配置](OpsPilot-V1.0运行手册.md) 及 [V1.1 接收器调优](OpsPilot-V1.1运行手册.md#2-分步启用)。通用启动器读取环境变量。Windows 常驻入口会清除继承的 `OPSPILOT_*` 并按已绑定制品加载配置，本版没有为该站点切换制品或启用聚合。

| 配置 | 用途 |
| --- | --- |
| `OPSPILOT_EVENT_MODE=off` | 默认模式。新实例按单告警派发，历史成员仍更新原事件，待处理的到期任务继续补扫 |
| `OPSPILOT_EVENT_MODE=active` | 仅在已登记路由上按指定策略接收新成员 |
| `OPSPILOT_EVENT_RULES_FILE` | 服务端本地 JSON 文件。开启聚合时必须可读，非法规则阻止接收器启动 |
| `OPSPILOT_HOTSPOT_MODE` | 独立的 Redis 开关。`off` 不访问 Redis，`observe` 只预估限流，`enforce` 才会推迟派发 |
| `OPSPILOT_AUTOMATION_FILE` | 工单侧原有授权文件，事件授权默认关闭。实际模型预算和有效期必须另行确认 |

[示例规则](../../examples/opspilot-v12-events.json) 对应 [冻结样本](../../fixtures/v12/inputs.json) 中的 `qa-index / indexing / staging`。先在 `OPSPILOT_ROUTES_FILE` 的这条路由中登记两条索引规则和互相独立的凭据，服务登记的 `observations.alerts` 要指向同一来源、属主、读取与重试凭据。身份、服务版本及执行目标均从服务端取得。已准备好隔离路由和凭据时可仅做启动校验。

```powershell
$env:OPSPILOT_EVENT_MODE = 'active'
$env:OPSPILOT_EVENT_RULES_FILE = (Resolve-Path -LiteralPath 'examples/opspilot-v12-events.json').Path
go -C control run . --check-config
```

校验只检查静态配置。接收器连接控制库后还会核对历史路由归属及策略快照。每个策略最多包含 64 条已登记规则。同一路由内同一规则只能属于一个策略。每次变更策略内容必须递增 `revision`。在维护窗口统一更新所有接收器。已有未确认派发时，先保留原规则的路由登记与历史版本 `previous_versions`，防止接收端无法核验旧载荷。更换属主需要新的受控来源，禁止复用历史身份。

**双接收器切换**　启动时即使还没有事件，已登记属主的接收器也会按库内归属更新既有实例并接管补扫。新实例由最先提交的接收器按本机规则决定是否归组。关闭聚合的接收器启动时会封闭该路由原窗口。混用配置仍可能使新实例分开建单。切换时应先停写，停止旧进程，核对所有接收器的制品、路由、版本、开关和策略，再统一启动并复核后恢复接入。遇到 503 按原实例键重试，不得更改指纹或触发时间。

**旧数据核查**　若出现 `event membership inconsistent`，保持停写。接收器在启动扫描时发现活动事件的成员数、活动等级或严重派发缺失等异常，尚未执行本次封窗与补扫。对照[启动校验](../../control/events.go)按报错路由复核 `events` 中的活动数和等级、`event_alerts` 对应的 `alerts.status`、`alerts.severity` 及 `incident_jobs`。保留现场快照、原投递记录与 `event_timeline`，核对既有工单和未知回执。末次恢复无法证明历史升级时刻。先在隔离副本核实修正方案，不得直接重写任务或跳过校验。

- **窗口**　仅同租户、属主、来源、服务、环境、服务版本、策略及策略修订可合并。按数据库时钟从首次接收起固定 30～900 秒，左闭右开，重投不续期。源触发跨度超过窗口时独立建单，原事件时间线标记 `member_excluded`。缺少能可靠区分同服务两个集群、队列或数据源的标识时，这类规则应留在独立路径。
- **优先级**　`critical`、`high` 和未识别的 `unknown` 当次事务写入派发意图，包括仅记录策略。已有任务的事件仍只重试原任务。`immediate` 在首次触发时建单。`threshold` 统计 2～100 个不同活动实例，到期仍活动时 `on_expiry=ticket_if_active` 兜底。`record_only` 仅接受人工补单和上述严重度覆盖。未命中策略的已登记告警独立建单。
- **授权**　[授权结构示例](../../examples/opspilot-v12-automation.json) 已过期，只用于核对字段。即使设了 `allow_events=true`，同一条有效授权仍需覆盖所有成员的规则和历史等级。示例授权仅覆盖一条规则，不能授权两种索引信号的自动联合诊断。领取时重查状态、暂停、冷却、预算和数据范围。失败或全部恢复要核查跳过原因。未知回执或临时不可读会有限重试，最终释放预留。真实服务不得照抄演练授权。
- **边界**　自动准入只在初次建单尝试一次。成员变化不会自动重跑。人工和排队诊断核验同一事件关联，冻结当前修订、各规则计数及最多 20 条明细。先取主实例、严重实例和不同规则的代表。查看报告中的省略数、超出诊断时间窗的信号和反证，其他成员可分页核对。恢复检查点时复用原快照与调用账本。事件工单阻断修复动作。

## 4. 值班排查

1. **为什么没有工单**　从告警中心核对匹配条目与实例触发时间。`resolved` 先到时不会创建新事件或工单。事件详情显示策略、截止时间、活动数和派发状态。`none` 时核对阈值、是否提前全部恢复及仅记录策略。`pending`、`running` 表示未确认，`completed` 才展示主工单 ID。`failed` 时查错误码和时间线。
2. **如何补单或重试**　有权限的 operator 可对未建单事件填写原因并提交。超时后保持原请求键、修订和相同内容。遇到修订冲突先刷新核查。永久失败时从任一成员核对失败原因，确认可重试后沿用原派发 ID。出现未知回执先按 `job_id == incident_id` 核实工单及投递摘要，禁止换 ID 重投。
3. **如何处理误合并**　填写原因、标记误合并并封窗，核查已有成员与历史证据。新实例另行判断。原映射不会自动拆分，未决阈值仍保留到期兜底。调整下一版策略前先用独立标注重放。
4. **为什么无法修改关联字段**　事件工单的服务、环境和服务版本在建单时确定。修改它们返回 `409 EVENT_SCOPE_IMMUTABLE`。其他字段仍按修订和工单锁规则编辑。登记有误时保留原单和审计，在正确范围内独立跟进。
5. **为什么没有自动诊断**　查看队列中的 `NOT_AUTHORIZED`、`EVENT_NOT_AUTHORIZED`、`AUTHORIZATION_CHANGED`、`EVENT_RECOVERED`、`DELIVERY_NOT_CONFIRMED` 等原因。上游不可用时保留待核查状态。确认授权后才能启动新的诊断。新增成员或恢复只改变当前详情，旧报告仍引用原修订。
6. **何时结案**　监控恢复只表示没有活动实例。人工确认业务恢复前核对证据，结案会先幂等封窗。封窗成功但结案失败时，原工单状态保留，核对后按原请求重试。

### 查询与计数

- 工作台从 FastAPI 的 `/api/v1/events` 查询，`service` 和 `environment` 必填。列表支持 `status`、`severity`、`start`、`end` 与 `after`。详情、`/alerts` 和 `/timeline` 可见范围由当前身份决定。人工动作 `/ticket` 与 `/seal` 需要 `expected_revision`、`request_key` 和 `reason`。诊断快照只供内部受限读取。
- 导入 [V1.2 Grafana 看板](../../monitoring/opspilot-v12.json)，选择仅包含目标环境的 Prometheus 数据源。原看板继续适用于 V1.1。`opspilot_alert_instances_total` 含恢复先到，`opspilot_event_members_total` 统计新成员，`opspilot_events_created_total` 统计新事件。上游失联或统计窗口不完整时不能把未知解释为零流量。
- `opspilot_dispatch_created_total` 等于 `opspilot_dispatch_firing_total`、`opspilot_dispatch_manual_total`、`opspilot_dispatch_expiry_total` 之和。热点中的 `new_jobs` 只计触发直接产生的任务，每桶不得超过 `firing`。`opspilot_dispatch_completed_total` 表示确认交付。进程计数会重置，跨库审计以数据库为准。
- 快速核对时，在一致停写点从控制库取 `incident_jobs.id / alert_id / event_id / event_revision / ticket_reason / state`，按任务 ID 与工单库 `incidents.id` 及 `event_ticket_links.incident_id` 做双向差集。检查成员是否指向同一路由和版本，已确认的事件任务是否对应唯一的关联行。分开核对未决、失败、仅记录和已确认数量。不得把成员联表后的行数当作工单数。

## 5. 迁移与回退

实际环境变更须另外授权。先确定负责人、可停写时间和备份位置，再执行[基础备份恢复流程](OpsPilot-V1.0运行手册.md)。两个库必须一并保存和核查。

1. **准备**　记录制品指纹、配置与路由版本、两库版本、未完任务、时间线和回执状态。暂停外部接入、同步写入和诊断调度，等在途请求完成或记下未知回执。将同一停写点的两库和配置备份到受控位置，先在独立目标恢复并核对。
2. **升级**　先升级工单读取方及工单库，依次执行版本 6 的事件关联和 7 的关联范围保护。若 v6 关联已错位，迁移回滚。按原始投递摘要、登记和人工审计核查，禁止静默改归属或跳过迁移。再升级控制库至 3 及接收器，最后更新工作台。一个工单库只能由一个调度器管理。
3. **默认关闭验证**　用 `off` 复核两端 `/readyz`、路由、旧任务原 ID、已结案历史、队列和同步心跳。对照通过后才能评估在明确的小范围启用。Windows 站点还需单独核对启动器、`release.json` 和设置与制品的绑定。
4. **停用聚合**　遇到严重告警漏派、错误归属、重复建单或不明差异时停写并核对责任。统一切换 V1.2 接收器为 `off`。重启后原窗口应已封闭，已有成员的重投和恢复仍归原事件，未决阈值继续补扫，原任务按原 ID 续派。开关不降库。
5. **回旧制品**　V1.1 Go 只支持控制库 2，禁止直连控制库 3。保留切换后的两库及增量清单，把切换前两库恢复到独立目标，再启动旧版核对历史与未决任务。对切换后的事件、人工操作、诊断记录及未知回执逐项保全和复核。未确认增量补偿方案前禁止切流或将多成员事件拆成旧版单告警批量重投。
6. **复盘**　T12 会在两个停写点分别核对表内容摘要。Docker 路径用 `pg_dump` 与 `pg_restore` 恢复到新测试库，本地工具路径停机复制临时集群并以另一端口启动副本。报告中的 `cutoff` 为数据库时间，`backup_s` 和 `restore_s` 为演练备份及恢复到摘要核对完成的用时，业务续派和回执确认另计。演练数据量很小，不能据此承诺实际恢复时间。

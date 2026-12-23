# OpsPilot 仓库协作指南

本文件适用于仓库根目录及其子目录。先读 [README](README.md) 了解平台流程。运行手册、开发计划与验收记录见[文档导航](README.md#文档导航)。本机如有 `docs/` 可直接查阅，新检出无需恢复本机资料。

## 开始工作

- 先看 `git status -sb`、`git diff` 和 `git diff --cached`。保留用户已有改动，按任务范围选择要提交的文件。
- 从仓库根目录运行命令。Windows 使用 `.\.venv\Scripts\python.exe`，Linux 使用对应虚拟环境的 `python`。Python 3.12 的依赖见 `requirements.txt`，MCP 另用 `requirements-mcp.txt`。Go 1.26+ 模块在 `control/`，前端锁文件在 `front/agent_front/`。
- 发现 `tmp/opspilot-v1/enabled` 时，先运行 `.\.venv\Scripts\python.exe scripts/opspilot_site.py status`。常驻站点使用工作台 5174、接收器 8091 和独立服务登记，观察用 Redis 绑定 `127.0.0.1:16379`。日常开发隔离目录、端口、数据库和 Redis。每个工单库只运行一个 Python 调度实例。
- 通用启动器 `scripts/opspilot.py` 读取环境变量。[Windows 站点](README_LOCAL.md#常驻实例)用 `.\ops.ps1` 查看状态、`.\ops.ps1 check` 校验配置。[本机配置](config/README.md)按站点放在 `config/sopilot/` 和 `config/docpilot/`，勿提交。SOPilot 的 `v11.local.json` 绑定对应制品。运行版本以各站点状态和 `release.json` 为准。
- V1.2 和 V1.3 沿用 `autonomous_v2` 诊断引擎。优先沿用现有 FastAPI、Go、PostgreSQL 和 Vue 3 实现。用户界面、操作提示和项目说明使用中文，接口字段、状态码和命令保留原名。

## 多会话协作

- **主会话**维护 `main`，确定需求、跨模块契约和验收标准，复核提交并更新计划。关键决定写入仓库，方便新会话接手。
- **开发会话**每个任务用独立工作树和 `codex/…` 分支。先核对目录和分支，隔离端口、测试库和运行目录。实现方式自主决定，涉及契约变更时同步主会话。
- **OpsPilot 部署会话**负责部署准备、两仓发布目标与 CI 核对、变更窗口、备份、接入、回退和证据记录。与主会话协调 DocPilot 主机包、网络及标签契约，保留 SOPilot 原站点。
- **交付**在任务分支提交，交回分支名、提交号、验证结果和遗留风险。合并、推送、构建发布和主机切换按各自授权范围执行。开发验收通过后仍需核对上线条件。

## 按改动定位

| 任务 | 主要入口 | 对应测试 |
| --- | --- | --- |
| 接收告警、批写、发布记录与派发 | [Go 代码导览](control/README.md)，`control/internal/` 下的 `routing/`、`httpapi/`、`intake/`、`postgres/`、`dispatch/`，`app/api/control_bridge.py` | 各包的 `*_test.go`、`tests/api/test_control_bridge.py` |
| 事件归组、建单与查询 | `control/internal/event/`、`control/internal/postgres/event*.go`、`control/internal/httpapi/events.go`、`app/api/events.py`、`app/providers/events.py`、`app/storage/incidents.py` | `control/internal/postgres/*_test.go`、`control/internal/event/policy_test.go`、`tests/api/test_events.py`、`tests/storage/test_event_migrations.py` |
| 联合诊断与事件演练 | `app/workflow/event_context.py`、`app/evidence/events.py`、`app/workflow/queueing.py`、`scripts/rehearse_v12.py`、`scripts/v12/` | `tests/workflow/test_event_context.py`、`tests/storage/test_operations.py`、`tests/tools/test_v12_replay.py` |
| 热点、配额、指标与告警查询 | `control/internal/hotspot/`、`control/internal/metrics/`、`app/api/alerts.py`、`app/observability/telemetry.py`、`monitoring/opspilot-v11.json` | `control/internal/hotspot/*_test.go`、`control/internal/httpapi/server_test.go`、`tests/api/test_alerts.py` |
| 服务登记、自动授权和队列 | `app/providers/operations.py`、`app/api/operations.py`、`app/workflow/queueing.py`、`app/workflow/admission.py`、`app/storage/queue.py` | `tests/api/test_operations.py`、`tests/storage/test_operations.py` |
| 身份、接口和数据源 | `app/identity.py`、`app/api/auth.py`、`app/api/common.py`、`app/providers/` 下的 `http_client.py` 和 `observations.py` | `tests/api/`、`tests/tools/test_registered_provider.py`、`tests/architecture/test_structure.py` |
| 诊断、证据、调用预算与恢复 | [Python 代码导览](app/README.md)、`app/agents/`、`app/tools/`、`app/evidence/`、`app/runtime/`、`app/storage/` | `tests/workflow/`、`tests/tools/`、`tests/storage/` |
| 修复、审批与执行 | `app/repairs/`、`app/api/repairs.py`、`app/api/rule_path.py` | `tests/workflow/test_symptom_verification.py`、`tests/workflow/test_worker_rule_path.py`、`tests/workflow/test_v2_manual_repair.py`、`tests/storage/test_v2_manual_repair.py` |
| 工作台 | `front/agent_front/src/` 下的 `App.vue`、`IncidentPanel.vue`、`AlertPanel.vue`、`EventPanel.vue`、`EventView.vue`、`AlertHeat.vue`、`OperationsPanel.vue` | 类型检查、生产构建，涉及交互时验证实际页面 |
| V1.3 云端控制与独立工作台 | [云端手册](deploy/cloud/README.md)、`deploy/cloud/`、`scripts/opspilot.py`、`scripts/opspilot_tunnel.py`、`.github/workflows/opspilot-release.yml` | `tests/tools/test_opspilot_cloud.py`、`tests/tools/test_registered_provider.py`、`scripts/rehearse_v13.py` |
| 多服务接入 | [服务配置](deploy/profiles/README.md)、`scripts/opspilot_profiles.py`、`scripts/opspilot.py`、`deploy/cloud/` | `tests/tools/test_opspilot_profiles.py`、`tests/tools/test_opspilot_cloud.py`、`control/internal/httpapi/server_test.go` |
| 常驻启停和东京同步 | `scripts/opspilot.py`、`scripts/opspilot_state.py`、`scripts/opspilot_site.py`、`scripts/sopilot_relay.py`、`docker-compose.observer.yml` | `tests/tools/test_opspilot_site.py`、`tests/tools/test_opspilot_supervisor.py`、`tests/tools/test_sopilot_relay.py` |
| 隔离演练、重放与对账 | `scripts/rehearse_v1.py`、`scripts/rehearse_v11.py`、`scripts/v11_report.py`、[演练内部模块](scripts/v11/) | `tests/tools/test_v11_replay.py`、[分场景验收](README.md#文档导航) |

## 变更时保持的行为

1. 告警以来源、服务、环境、指纹和触发时间标识实例。重试沿用原派发 ID，恢复先到不创建新工单。跨 Go 和 Python 修改契约时，同时检查两端的鉴权、时间精度和幂等测试。
2. 从服务端身份和登记配置取得租户、用户、数据源和可执行目标。前端和模型只提交允许的参数。新增入口要覆盖越权、重复提交和上游失败。热点查询与历史筛选使用相同的服务、环境和规则范围。
3. 保留模型与工具预算、检查点、证据引用和信息缺口。外部响应未知时保留调用账本，先核查再决定是否重试。采集失败、业务故障、根因确认和人工结案分别判断。
4. 诊断只读。平台修复默认关闭，只有服务端 `OPSPILOT_REPAIRS_ENABLED=1` 才允许人工修复流程或预发 Worker 规则。关闭时保留建议、核查、结案和历史查询。启用后仍需登记、授权、执行前复核及恢复验证，人工审批和执行分开。证据缺失、过期或无法解析时阻断动作。涉及付费模型、向量化、部署或真实服务写入时按已获授权的对象、次数和预算执行。普通开发使用免费路径。
5. 数据库结构有变更时检查两条迁移链。工单库见 `app/storage/migrations/` 与 `app/storage/runs.py`，控制库见 `control/internal/postgres/` 下的 `schema.sql`、`v2.sql`、`v3.sql` 和 `store.go`。保留旧迁移，验证新库初始化与旧库升级。
6. `app/runtime/version.py` 按应用源码字节生成版本指纹。运行检查点恢复测试时避免同时改写 `app/`。`archive/`、冻结案例和评估结果有哈希或换行约束，尊重 `.gitattributes`，避免全仓格式化或批量换行转换。
7. PostgreSQL 保存告警、事件、派发和工单。事务提交后才更新热点计数。`OPSPILOT_HOTSPOT_MODE` 独立控制 Redis，`off` 不访问 Redis，`observe` 只记录预计限流，`enforce` 才能延后派发。保留 Redis 降级路径、路由公平性、重试和租约恢复。Windows 观察站点只支持 `off` 和 `observe`。
8. 区分 HTTP 请求、匹配的告警条目、新增派发、实际建单和诊断准入。`OPSPILOT_SERVICE_MAX_AUTO_PENDING` 按租户、服务和环境统计 `waiting` 与 `leased` 自动任务，保留全局上限和人工入口。调整并发后同时验证重复投递、跨服务派发和两库对账。
9. `OPSPILOT_EVENT_MODE` 默认 `off`。只让全新独立触发走快速写入，冲突时回到事务内核对成员归属。即使启动时没有历史事件，关闭聚合的接收器也要处理已有成员的升级、恢复和到期。复用成员统计前锁定事件并核对修订。原派发 ID、载荷和历史关联保持不变。
10. 事件自动诊断要求 `allow_events` 和覆盖所有成员的同一条有效授权。恢复须复用原快照、证据与调用账本。事件工单锁定服务、环境和版本，禁用真实修复。升级或关闭聚合均须保留原成员的恢复和未决任务。

## V1.3 部署边界

- 单机默认模式保持不变。独立工作台用 `OPSPILOT_MODE=workbench`、`tmp/opspilot-docpilot/`、独立身份和工单库。禁止继承控制库、Redis、东京同步、自动策略和修复配置。端口与路由先核对，未获授权不启动真实站点。
- 云端三容器独立成项目，Redis 先用 `observe`，事件模式 `off`。仅监控专网连接 Go 和 DocPilot 两个监控服务。演练的临时 SSH 容器不能代替 ECS 网关来源限制验收。
- 同配置发布核对提交、候选摘要、当前摘要、Compose 和主机快照五项。预检、运行与回退使用同一只读快照。路由、事件、凭据、网络、迁移和 DocPilot 主机包变更单独评审。不要打印完整 Compose 环境、令牌或连接串。
- 单规则接入须同步限制上游转发和 Go 路由，保留资源标签、原接收路径及恢复通知。核对提交、入库、派发、回执、独立业务验证和人工结案。电脑离线时只记录云端就绪。

## 验证

先跑关联测试，再按影响范围扩大。以下示例适用于已安装依赖的 Windows 环境。完整 CI 配置见 [checks.yml](.github/workflows/checks.yml)。

```powershell
$env:PYTHONPATH = (Resolve-Path -LiteralPath 'app').Path
$env:PYTHONUTF8 = '1'
.\.venv\Scripts\python.exe -m unittest tests.api.test_operations tests.api.test_alerts tests.tools.test_sopilot_relay tests.tools.test_v1_observations -v
.\.venv\Scripts\python.exe -m unittest tests.tools.test_opspilot_site tests.tools.test_opspilot_supervisor tests.tools.test_v11_replay -v
.\.venv\Scripts\python.exe -m unittest tests.tools.test_v12_contracts tests.tools.test_v12_replay tests.api.test_events tests.workflow.test_event_context -v
.\.venv\Scripts\python.exe main.py --fake --case case_001 --output output/v2-demo
.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -p 'test_*.py'
go -C control vet ./...
go -C control test -count=1 ./...
node --test front/agent_front/scripts/check-v12-contracts.mjs
npm.cmd --prefix front/agent_front run build
```

- 新检出时先安装依赖。`npm.cmd --prefix front/agent_front ci` 会重建该项目的 `node_modules`。修改 MCP 时追加 `python -m unittest tests.tools.test_mcp_server -v`。
- 数据库集成测试涉及建表、并发和清理数据。`INCIDENT_TEST_POSTGRES_DSN`、`INCIDENT_TEST_RUNBOOK_DSN`、`OPSPILOT_CONTROL_TEST_DSN` 仅指向独立的 `*_test` 库。`OPSPILOT_REDIS_TEST_URL` 仅指向一次性 `redis://127.0.0.1:<测试端口>/15`。未提供时部分测试跳过，报告中列清跳过项。CI 在 Linux 上运行 `go -C control test -race ./...`。
- V1.3 先运行 `.\.venv\Scripts\python.exe -m unittest tests.tools.test_opspilot_cloud tests.tools.test_registered_provider tests.tools.test_control_deployments -v`。构建前端与本地镜像后按[隔离冒烟](deploy/cloud/README.md#从隔离冒烟开始)串行运行 `scripts/rehearse_v13.py`。四规则回放、真实业务规则、浏览器报告、主机审批与同规格容量分开记录，禁止在业务项目注入故障。
- V1.2 按[手册](README.md#文档导航)运行 `scripts/rehearse_v12.py --scenario smoke --seed 42`，预期 2 个实例、1 个事件、1 张工单。改接收或派发时重点跑 T07 双接收器和 T08 重试，改迁移或回退时跑 T01、T12。后两项、T03 与性能对照需要本地保留 V1.1 基线提交 `db0ca11`。
- 正式性能对照固定三轮，串行运行。保留无效轮、首次错误与未达标结果。区分候选版本与整套对照结论，基线超标也保留 `performance_missed`。
- V1.1 在前端构建完成且本地镜像就绪后，运行 `.\.venv\Scripts\python.exe scripts/rehearse_v11.py --scenario smoke --seed 42 --batch-write --workers 2 --mode observe`。核对 `summary.json` 的 `outcome`、10 张工单和对账差异。限流、断连、回退和页面交互各有独立场景，见[运行手册](README.md#文档导航)。
- Docker Desktop 和缓存镜像就绪后，`.\.venv\Scripts\python.exe scripts/rehearse_v1.py --queue-tests` 运行队列专项和双服务演练。`--checks` 增加检查点与 pgvector 等测试。默认使用免费适配器，`--live-once` 会触发真实付费诊断。
- 修改工作台时检查加载、空数据、异常、权限和重复点击。核对告警、队列与工单使用同一关联 ID。可在隔离演练中使用 `--inspect`，详见运行手册。

## 交付

- `tmp/opspilot-v1/` 存有常驻制品、备份、令牌、Redis 密码与 ACL、同步进度。保留该目录。`.env`、`*.local.json`、本机部署记录、数据库转储、原始日志以及 `output/` 留在本机。文档和看板使用占位符或脱敏汇总。
- 新增文件先检查 `git status --short -uall` 和 `git check-ignore -v`。`docs/` 与 `archive/` 只在本地维护。版本计划与验收记录放在 `docs/plans/`，任务书放在 `docs/tasks/`，部署与回退步骤放在 `docs/runbooks/`。共享说明放在对应 README，链接使用仓库内已跟踪的文件或固定版本。保留架构测试的退役路径和函数校验值，只有本地归档完整性检查需要原件。
- 提交前检查 `git diff --check`、`git diff --cached --check` 和暂存文件清单。说明改动、验证范围、跳过项和运行风险。源码提交、部署切换和远端发布分别记录。
- 推送后按提交 SHA 核对 [Linux CI](.github/workflows/checks.yml) 的 Go 竞态、Python、MCP、前端和 PostgreSQL 集成结果。升级前备份两库，停写并统一接收器配置。V1.1 制品禁止直连 V1.2 控制库。

# OpsPilot 生产试点实施方案

本文保留首批试点的设计与演练记录。当前安装、迁移和回退步骤以 [V1.0 运行手册](../runbooks/OpsPilot-V1.0运行手册.md)为准，后续验收见 [V1.0 开发计划](OpsPilot-V1.0开发计划.md)。

## 交付目标

以 SOPilot 东京索引 Worker 为首个试点。值班员能在现有工单工作台看到来自真实告警的事故，按现有预算授权启动只读诊断，核对证据，并按索引任务成功及队列恢复情况确认处置结果。真实发布事件进入同一排查链路，供诊断查询。接入使用 Alertmanager 的独立接收器，值班通知照常由现有配置发送。

## 首版边界

| 组件 | 数据和职责 |
| --- | --- |
| Go 控制服务 | 接收经过身份验证的 Alertmanager 通知及发布事件，持久化告警实例、发布记录和待派发任务。在 PostgreSQL 事务内关联告警与任务，使用有界后台执行、租约和重试向 Python 交付工单。 |
| Python API 与诊断 | 保持工单、诊断、检查点、证据和审批修复的唯一写入方。为 Go 提供限定身份和服务范围的幂等建单接口。诊断继续走现有工单入口和调用预算。 |
| PostgreSQL | Go 用 `opspilot_control` schema，Python 继续使用现有存储。可共用数据库实例，部署时用独立数据库角色限制写权限。 |
| Prometheus、Loki、Alertmanager、Vue | 复用已有数据源、告警路由和工作台。告警、诊断运行、修复各自保留状态，由人确认业务事故恢复。 |

首批只为一个登记服务和一种告警建立工单。每个来源、fingerprint 和开始时间组合表示一次告警。重复通知更新同一实例，恢复消息只更新对应实例，恢复先到时保留该状态。不同告警的归并在收集历史回放和误合并样本之后增加。发布事件通过受限来源提供给 `get_recent_changes`。Go 进程只执行入库和任务派发，生产试点的模型调用由值班员显式发起。

Go 使用标准 HTTP 库、一个常驻进程和 PostgreSQL。按实际用量再评估缓存、扩容和独立执行节点。可执行动作继续使用现有审批和验证链路，首个生产试点对业务系统只读。

## 实施顺序

1. **告警到工单。** 实现 Go Webhook、告警和任务同事务保存、后台租约认领。Python 提供内部幂等建单接口，按固定租户、用户、服务和环境独立校验。重试携带同一工单 ID，重复请求回读已有工单。新增数据库结构可以独立于现有应用部署。
2. **接入发布和诊断。** 接受一条真实 CI/CD 发布事件的服务、环境、版本、发生时间和原始链接。让现有变更工具按诊断范围读取发布事件，记录来源。使用真实告警创建工单，通过既有界面启动只读诊断。
3. **预发演练与生产旁路。** 构建 Go 和现有应用制品，将服务部署在能稳定访问登记观测源的私网环境。接入就绪探针和入口监控，验证重启、数据库中断、备份恢复和接收器停用。先用隔离数据库回放，之后接入 SOPilot 现有告警的副本和真实发布事件。
4. **根据试点结果扩大使用。** 用人工复核的事故调整归并规则和诊断准入。扩至多团队时增加共享归属和权限；启用自动诊断前确定各服务的预算与积压策略。预发用一个登记动作验证审批、回执和持续业务恢复，确认结果未知时走人工核对。

## 验收

- **接入和持久化。** 重复、并发、恢复先到、同一指纹再次触发、错误身份和服务映射都能复测。数据库提交失败时返回失败以便发送方重试。成功响应后重启，未完成派发仍可继续。
- **跨服务重试。** 人为丢弃首次建单成功响应，派发重试后工单仍只有一张。Webhook 接收成功无需等待 Python。发送恢复消息只记录告警恢复。工单可以通过现有工作台读取和诊断。
- **发布证据。** 重复部署事件只保留一份，越权或范围外事件无法进入报告。现有诊断能查询时间窗口内的发布来源，排查人可以核对原始发布记录。
- **生产试点。** 在预发演练通过后确认生产旁路能够收到现有告警和发布事件，核验 Prometheus 和 Loki 的采样新鲜度与引用。记录告警到首份可核验证据的时长、人工排查耗时和单事故模型成本，披露实际事故数。合成回放用于回归，生产效果使用真实值班案例与人工复核。

## 回退

关停 Go 的告警接收器和派发进程即可暂停试点。保留 PostgreSQL 告警、任务和审计记录，核对在途任务后，以原请求 ID 恢复派发。现有值班通知和 Python 工单入口负责人工处置。首次启用与恢复都先在隔离环境验证重放。

## 首批代码与本地验证

首批已通过本机隔离 PostgreSQL 上的组件测试和 Go 到 Python 的 HTTP 联调。联调覆盖告警重复投递、建单提交后首次响应丢失、后台重试、告警恢复、工单继续保持打开，以及诊断工具读取发布记录。SOPilot 的真实告警与发布来源将在预发演练后进入生产旁路验收。

仓库根目录的 `control/` 是独立 Go 模块，要求 Go 1.25 或以上版本。先按[本地启动说明](../../README_LOCAL.md)启动 Python 和 PostgreSQL，再另开终端运行 `go -C control run .`。本地开发时 Go 可以在空库中初始化自己的 schema。预发和生产先备份控制库，再用迁移身份按顺序执行 `control/schema.sql` 和 `control/v2.sql`。已有版本 1 的控制库只需执行后者。迁移完成后使用低权限账号运行服务。Go 启动读到当前 schema 版本后会跳过 DDL。通过私网或 TLS 反向代理限制内部接口可达范围。

Go 运行角色需要 `opspilot_control` 的 `USAGE`、版本表的 `SELECT`、`alerts` 和 `incident_jobs` 的 `SELECT, INSERT, UPDATE`、`deployments` 的 `SELECT, INSERT`。V1.0 还需为 `route_owners` 授予 `SELECT, INSERT, UPDATE`，为手动重试的审计表 `retry_audit` 授予 `INSERT`。Python 核心表同样由迁移身份预建，运行角色只访问自己的 schema。启用 PostgreSQL 检查点时，部署前一并预建检查点表。恢复到新数据库后要重新核对库级 `CONNECT`、schema 和表的权限。

| 配置 | 用途 |
| --- | --- |
| Go 的 `OPSPILOT_CONTROL_DSN`、`OPSPILOT_CONTROL_ADDR` | Go 数据库连接和监听地址。地址默认 `127.0.0.1:8090`。 |
| Go 的 `OPSPILOT_SOURCE_ID`、`OPSPILOT_SERVICE`、`OPSPILOT_ENVIRONMENT`、`OPSPILOT_SERVICE_VERSION` | 固定来源、目标服务及版本。服务、环境、版本与 Python 登记一致。保持来源 ID 跨版本稳定。 |
| Go 的 `OPSPILOT_ALERT_LABEL_SERVICE`、`OPSPILOT_ALERT_LABEL_ENVIRONMENT`、`OPSPILOT_ALERT_NAME` | 匹配 Alertmanager 的 `service`、`environment`、`alertname` 标签。配置精确值。东京规则缺少 `service` 标签时，可配置 `OPSPILOT_ALERT_LABEL_JOBS=tokyo-api,tokyo-index-worker` 按已登记的 `job` 匹配，仍核验告警名称和环境。非匹配告警计入 `ignored`。 |
| Go 的 `OPSPILOT_BRIDGE_URL` 和两端的 `OPSPILOT_BRIDGE_TOKEN` | Python API 地址，以及专用于内部工单交付的共用令牌。 |
| Python 的 `OPSPILOT_BRIDGE_TENANT_ID`、`OPSPILOT_BRIDGE_USER_ID`、`OPSPILOT_BRIDGE_SERVICE`、`OPSPILOT_BRIDGE_ENVIRONMENT` | 固定工单归属与允许范围。该用户必须在 Python 服务登记中有访问权限，并用其现有身份在工单工作台查看。 |
| Go 的 `OPSPILOT_ALERT_TOKEN`、`OPSPILOT_DEPLOYMENT_TOKEN`、`OPSPILOT_DEPLOYMENT_READ_TOKEN` | 分别用于告警写入、发布写入和发布读取。四个 Go 令牌使用不同的 32–512 字符值。 |

**告警入口**为 `POST /api/v1/webhooks/alertmanager`。Alertmanager 配置独立的 Webhook 接收器，使用告警令牌，开启恢复通知并完整发送告警批次。正常提交返回 `202` 和匹配、忽略、上游截断数。Go 保存已授权的标准化字段。回放时，如果先收到恢复状态，则该实例不会派发；如果已受理过触发，即使派发前收到恢复，仍保留该次事故的历史工单。Python 工单的观测窗口为告警开始前 15 分钟至开始后 30 分钟。

**发布入口**为 `POST /api/v1/webhooks/deployments`。由现有发布流程在部署成功后发送，使用发布写入令牌。JSON 示例使用占位值。

```json
{
  "deployment_id": "index-worker-20261211-001",
  "service": "sopilot-tokyo",
  "environment": "production",
  "version": "2026.12.11",
  "occurred_at": "2026-12-11T01:00:00Z",
  "url": "https://ci.example.com/deployments/001"
}
```

原始链接使用无凭据、无查询参数和无片段的 HTTPS URL。相同部署 ID 和内容可重放，修改同一 ID 的不可变内容会返回 `409`。将下面的 `deployments` 字段合并到 Python 服务登记的 `observations` 对象中，保留已有字段。地址按实际接收器端口填写，并在 Python 进程中设置同值的读取令牌。诊断用 `get_recent_changes` 按服务、环境和时间窗口查询最新的发布记录。

```json
{
  "deployments": {
    "url": "http://127.0.0.1:8090",
    "authorization_env": "OPSPILOT_DEPLOYMENT_READ_TOKEN"
  }
}
```

`GET /healthz` 检查 Go 是否存活，`GET /readyz` 检查数据库连接。在预发排查未交付任务时查看 `opspilot_control.incident_jobs` 的 `state`、`attempt` 和 `last_error`。临时失败由后台重试。永久拒绝保留记录供运维核对。切换 Python 登记版本前先核对待派发工单，已接收告警的派发仍使用触发时的版本。

运行 `go -C control test ./...` 和 Python 的 `tests.api.test_control_bridge`、`tests.tools.test_control_deployments`。数据库测试分别使用 `OPSPILOT_CONTROL_TEST_DSN` 和 `INCIDENT_TEST_POSTGRES_DSN`，限定独立的 `*_test` 数据库。仓库 CI 为两类数据库测试提供独立服务。

## 2026-12-11 本机隔离预发演练

使用 Go 制品、安装后的 Python wheel、Vue 生产构建和独立 PostgreSQL。Python 停止期间接收告警，Go 重启后继续派发原任务，Python 重启后工单仍可通过同源工作台 API 读取。数据库断连期间就绪和接收接口返回 `503`，恢复后重投的新告警只创建一张工单。重复发布事件对应一份可查询证据。

使用 `pg_dump` 和 `pg_restore` 恢复到独立数据库，核对 2 条告警、2 个派发任务、2 张工单、1 条发布记录的内容一致。Go 与 Python 用各自受限账号重新读取恢复后的数据，4 项跨 schema 读写检查均被拒绝。演练记录存于本地 `output/opspilot_preprod_rehearsal_20261211/`。SOPilot 真实信号、正式值班身份和私网接入仍需现场验收。

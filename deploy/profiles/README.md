# 给 OpsPilot 增加服务

一个站点可以接收多套业务系统的告警。这里的订单、支付两个示例共用一个接收器和工作台，都有 `ApiDown` 规则。Go 先按令牌选路由，再按标签筛选条目。每个服务在 Alertmanager 里需要独立的 receiver 和令牌，可以使用同一个 Webhook 地址。

## 先看三个文件

| 文件 | 需要配置的内容 |
| --- | --- |
| [platform.json](platform.json) | 站点模式、启用的服务文件名、公共 Prometheus 地址和策略开关 |
| [services/orders.json](services/orders.json) | 服务身份、告警规则、令牌前缀、可查询指标 |
| [services/payments.json](services/payments.json) | 同名告警如何用不同服务标签、令牌和 PromQL 选择器区分 |

本目录是模板。实际配置放在受限的 `config/<站点>/` 下。每个服务有一份 `services/<名称>.json` 和一份私有的 `secrets/<名称>.json`，在 `platform.json` 的 `services` 中按文件名启用。文件名用小写字母开头，可包含数字、下划线和短横线。仅加载清单内的文件，最多 64 条路由，包含旧路由。

## 给已有站点加一个服务

以现有 DocPilot 独立工作台增加订单服务为例。以下是准备步骤，不会自动修改正在运行的服务。

1. 在 `config/docpilot/services/` 放入 [orders.json](services/orders.json)。将示例的租户和负责人改为本机 `auth.json` 中已有的 operator。使用实际服务名、环境、版本、来源、规则和唯一令牌前缀。检查指标查询确实限定了该服务和环境。
2. 新建 `config/docpilot/platform.json`，保留原来的 `routes.json`、`services.json` 和凭据文件。已有站点必须启用 `include_existing`，新增服务会排在原路由后面。

```json
{
  "mode": "workbench",
  "include_existing": true,
  "services": ["orders"]
}
```

3. 从仓库根目录导出不含令牌的合并路由。输出路径须为新文件。将这份文件交给受控主机用于[准备云端配置](../cloud/README.md#多服务路由)。保留双端完全相同的路由文件内容。

```powershell
.\.venv\Scripts\python.exe scripts/opspilot_profiles.py config/docpilot --export-routes tmp/routes-candidate.json
```

4. 通过已有的受控渠道取得新服务的四种工作台凭据，写入 `config/docpilot/secrets/orders.json`。键名见下表，文件内省略 `ORDERS_` 前缀。只将对应服务的告警写入令牌交给它的 Alertmanager，发布写入令牌交给发布端。不要复制整份云端环境到本机。
5. 执行 `.\ops.ps1 check docpilot` 并在云端分别做预检。预检不验证网络可达性。维护窗口内协调两端切换，确认就绪后再开启新服务的告警转发。旧进程在重启前仍使用原配置。

| 用途 | 每个服务的凭据文件键名 |
| --- | --- |
| 独立工作台和单机均需要 | `BRIDGE_TOKEN`、`ALERT_READ_TOKEN`、`RETRY_TOKEN`、`DEPLOYMENT_READ_TOKEN` |
| 仅 Go 所在端额外需要 | `ALERT_TOKEN`、`DEPLOYMENT_TOKEN` |

独立工作台仅使用既定专网的 Go 与 Prometheus 转发，所有新服务须由该 Prometheus 抓取。`observations` 只登记非空的 `metrics`。新建第二套专网、增加日志后端或启用自动诊断需要另行设计。工作台保持只读诊断，新增服务不会开启模型或修复。

## 单机站点

给现有 SOPilot 站点新增服务时，使用 `config/sopilot/`，将示例 [platform.json](platform.json) 中的 `include_existing` 改为 `true`。修改公共 Prometheus 地址，或在每个服务的 `observations.prometheus.url` 中指定独立的取证地址。东京同步器继续只读原来的东京路由；新增服务使用标准 Alertmanager Webhook。回环地址只允许本机访问，异机发送须先准备受控转发。

```powershell
.\.venv\Scripts\python.exe scripts/opspilot_profiles.py config/sopilot --init-secrets
.\ops.ps1 check sopilot
```

生成器只创建缺失的六项凭据文件，不轮换已有令牌。临时缺少文件、凭据重复或登记冲突都会阻止预检。Windows 下请先检查站点目录 ACL。不要把凭据放进服务描述、Git 或命令行。

全新单机实例可复制本目录的 `platform.json` 和 `services/` 到受保护的独立目录，保留 `include_existing: false`。沿用[单机启动器](../../README.md#本地完整运行)设置隔离的运行目录、两库、回环端口、桥接地址和身份文件，构建制品并初始化凭据。对 `scripts/opspilot.py check` 和 `up` 追加 `--profile config/<站点>`。原有环境变量启动方式继续可用。

## 配置边界与验收

- `route.label_service`、`route.label_environment` 默认沿用服务名和环境。监控侧标签不同时显式覆盖。只有缺失 service 标签时才匹配 `jobs`。服务的 `users` 默认只含负责人，扩展时必须保留负责人。可按需声明 `dependencies`。
- 单机可将 `event_mode` 设置为 `active` 并提供 `policies/events.json`，或将 `automation` 设为 `true` 并提供 `policies/automation.json`。两者默认关闭。启用前分别核对制品支持、规则、授权范围与预算。独立工作台的事件策略在云端管理。
- 首次核对时注意上游应保留 service、environment、alertname、fingerprint、startsAt 并发送恢复通知。检查接收结果的 accepted、ignored、truncated，再核对控制库派发 ID 和工作台工单 ID。重复触发不应重复建单，恢复通知不能代替人工结案。
- 在隔离环境运行 `python -m unittest tests.tools.test_opspilot_profiles tests.tools.test_opspilot_cloud` 和 `go -C control test ./internal/httpapi ./internal/routing`，Python 环境按[协作指南](../../AGENTS.md)设置。回退前先停新转发、核对未决派发与告警恢复，按原快照成组恢复配置。

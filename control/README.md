# Go 告警接收与派发

[项目首页](../README.md) · [跨服务调用链](../examples/architecture.md) · [接入与回退](https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.1运行手册.md)

从 [main.go](main.go) 开始。接收器仍是一个 [Go 模块](go.mod)，构建为一个进程。入口负责加载配置、连接数据库、装配各包和优雅停机。在仓库根目录运行 `go -C control build .` 即可构建。

## 按功能找代码

| 目录 | 职责 |
| --- | --- |
| [routing](internal/routing/) | 读取环境变量和路由文件，校验租户、服务、凭据和告警匹配规则 |
| [httpapi](internal/httpapi/) | HTTP 路由、鉴权、输入校验、状态码和响应 |
| [intake](internal/intake/) | 接收器、存储和派发共用的告警、发布记录及提交计数 |
| [event](internal/event/) | 事件策略、时间窗、建单条件和查询参数 |
| [postgres](internal/postgres/) | 数据库迁移、告警与事件事务、派发租约、历史查询和快照 |
| [dispatch](internal/dispatch/) | 共享工作池、路由公平性、重试和 Python 建单回执 |
| [hotspot](internal/hotspot/) | Redis 计数、窗口查询、配额和本地降级 |
| [metrics](internal/metrics/) | 进程计数器、延迟直方图和 Prometheus 输出 |

测试跟随对应包。需要真实控制库的跨包用例集中在 `postgres/`，避免多个测试进程同时改同一套表。[testkit](internal/testkit/) 只放共享测试样例和请求工具。

## 跟踪一次建单

| 顺序 | 去哪里读 | 关注什么 |
| --- | --- | --- |
| 1. 接收 | [令牌路由](internal/httpapi/routes.go) → [Webhook](internal/httpapi/server.go) → [标签匹配](internal/routing/config.go) | `POST /api/v1/webhooks/alertmanager` 按令牌、服务和环境筛选条目 |
| 2. 持久化 | [SaveAlerts](internal/postgres/alerts.go) → [归组与建单](internal/postgres/event_store.go) | 告警实例、事件变更与新增派发同事务写入。重投复用原任务，恢复先到不建单 |
| 3. 领取 | [工作池](internal/dispatch/pool.go) → [claimNext](internal/dispatch/dispatch.go) → [Claim](internal/postgres/dispatch.go) → [领取 SQL](internal/postgres/queries/claim.sql) | 共享池按路由轮转。先核对配额，再取租约。过期任务可重新领取 |
| 4. 交付 | [Deliver](internal/dispatch/bridge.go) → [Python 建单接口](../app/api/control_bridge.py) | 派发 ID 同时作为工单 ID。收到一致的回执才标记交付成功 |

手动重试和告警历史见 [重试入口](internal/httpapi/routes.go) 与 [告警查询](internal/httpapi/alerts.go)。[store.go](internal/postgres/store.go) 按顺序嵌入并执行 [schema.sql](internal/postgres/schema.sql)、[v2.sql](internal/postgres/v2.sql) 和 [v3.sql](internal/postgres/v3.sql)。

## 修改数据库查询

日常构建和运行无需安装 sqlc。告警列表、发布记录、路由绑定、派发、积压指标和事件时间线的 SQL 集中在 [queries/](internal/postgres/queries/)。[sqlc 配置](sqlc.yaml)直接读取上面的三份迁移，生成的 Go 代码放在 [db/](internal/postgres/db/)，随查询一起提交。

从 [postgres/](internal/postgres/) 的业务方法看起。`db.New(s.pool)` 复用连接池，事务内用 `db.New(tx)`。批量写入和事件聚合继续由原有的 pgx 事务处理。

改动查询或迁移后，使用 [sqlc 1.31.1](https://downloads.sqlc.dev/1.31.1) 在仓库根目录运行以下命令。CI 也会执行 `sqlc diff`。

```powershell
sqlc generate -f control/sqlc.yaml
sqlc diff -f control/sqlc.yaml
```

## 故障事件

`OPSPILOT_EVENT_MODE` 默认为 `off`。[规则解析](internal/event/policy.go) 绑定登记路由。[接收事务](internal/postgres/event_store.go) 按稳定顺序加锁并在同一事务写成员、时间线和派发意图。派发仍使用原 ID、租约和原始触发载荷。[操作入口](internal/httpapi/events.go)、[分页查询](internal/postgres/event_query.go) 和 [诊断快照](internal/postgres/event_snapshot.go) 分别检查凭据及范围。

即使本机启动时没有事件，关闭聚合后也会接管其他接收器创建的成员变更和[到期补扫](internal/postgres/event_expiry.go)。独立路径只插入新实例，遇到冲突时整批改走加锁的成员检查。开关切换仍需先停写并统一所有接收器的配置。

[运行手册](https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.2运行手册.md)包含配置、重放与双库回退。排查未建单时先区分未达阈值、仅记录、待确认和派发失败。人工与到期任务只计入派发总量及对应独立指标。

## 按现象排查

- **收到了 `202`，却没有工单**　先检查 `accepted`、`ignored`、`truncated`。若有匹配项，核对告警是触发还是恢复，再看派发状态与原工单 ID。
- **热点计数比工单多**　[提交后计数](internal/hotspot/tracker.go) 分别统计触发、恢复和新增派发。一次告警多次重投会增加通知数。热点查询见 [window.go](internal/hotspot/window.go)。
- **派发积压**　先查 [指标](internal/metrics/metrics.go) 的等待时间与错误，再核对 [Redis 配额](internal/hotspot/redis.go)。`observe` 只记录预计限流，`enforce` 才按配额延后派发。

## 验证

在仓库根目录运行。完整的 PostgreSQL 和 Redis 测试需要[独立测试环境](../AGENTS.md#验证)。

```powershell
go -C control vet ./...
go -C control test -count=1 ./...
```

跨 Go 与 Python 的变更还要核对[建单契约](../tests/api/test_control_bridge.py)并跑[隔离对账](https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.1运行手册.md#1-先跑一次小规模对账)。

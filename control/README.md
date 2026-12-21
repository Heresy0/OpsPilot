# Go 告警接收与派发

[项目首页](../README.md) · [跨服务调用链](../examples/architecture.md) · [接入与回退](https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.1运行手册.md)

从 [main.go](main.go) 开始。进程连接 PostgreSQL 控制库，绑定路由，按配置启动热点统计和派发任务，最后对外提供 HTTP 接口。Go 版本和依赖见 [go.mod](go.mod)。

## 跟踪一次建单

| 顺序 | 去哪里读 | 关注什么 |
| --- | --- | --- |
| 1. 接收 | [routes.go](routes.go) → [server.go](server.go) → [config.go](config.go) | `POST /api/v1/webhooks/alertmanager` 按令牌、服务和环境筛选条目 |
| 2. 持久化 | [store.go](store.go) 的 `SaveAlerts` 和 `saveAlertSQL` | 告警实例与新增派发同事务写入。重投复用原任务，恢复先到不建单 |
| 3. 领取 | [pool.go](pool.go) → [dispatch.go](dispatch.go) 的 `claimNext` | 配置共享池后按路由轮转。`claimJobSQL` 使用行锁和租约，过期任务可重新领取 |
| 4. 交付 | [dispatch.go](dispatch.go) 的 `deliver` → [Python 建单接口](../app/api/control_bridge.py) | 派发 ID 同时作为工单 ID。收到一致的回执才标记交付成功 |

手动重试和告警历史见 [routes.go](routes.go) 与 [alerts.go](alerts.go)。数据库结构见 [schema.sql](schema.sql)、[v2.sql](v2.sql) 和 [v3.sql](v3.sql)，升级逻辑在 [store.go](store.go)。

## 故障事件

`OPSPILOT_EVENT_MODE` 默认为 `off`。[规则解析](events.go) 绑定登记路由。[接收事务](event_store.go) 按稳定顺序加锁并在同一事务写成员、时间线和派发意图。派发仍使用原 ID、租约和原始触发载荷。[操作入口](event_api.go)、[分页查询](event_query.go) 和 [诊断快照](event_snapshot.go) 分别检查凭据及范围。即使本机启动时没有事件，关闭聚合后也会接管其他接收器创建的成员变更和到期补扫。独立路径只插入新实例，遇到冲突时整批改走加锁的成员检查。开关切换仍需先停写并统一所有接收器的配置。

[运行手册](https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.2运行手册.md)包含配置、重放与双库回退。排查未建单时先区分未达阈值、仅记录、待确认和派发失败。人工与到期任务只计入派发总量及对应独立指标。

## 按现象排查

- **收到了 `202`，却没有工单**　先检查 `accepted`、`ignored`、`truncated`。若有匹配项，核对告警是触发还是恢复，再看派发状态与原工单 ID。
- **热点计数比工单多**　[hotspot.go](hotspot.go) 分别统计触发、恢复和新增派发。一次告警多次重投会增加通知数。热点查询见 [hotspot_api.go](hotspot_api.go)。
- **派发积压**　先查 [metrics.go](metrics.go) 的等待时间与错误，再核对 [Redis 配额](hotspot_redis.go)。`observe` 只记录预计限流，`enforce` 才按配额延后派发。

## 验证

在仓库根目录运行。完整的 PostgreSQL 和 Redis 测试需要[独立测试环境](../AGENTS.md#验证)。

```powershell
go -C control vet ./...
go -C control test -count=1 ./...
```

跨 Go 与 Python 的变更还要核对[建单契约](../tests/api/test_control_bridge.py)并跑[隔离对账](https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.1运行手册.md#1-先跑一次小规模对账)。

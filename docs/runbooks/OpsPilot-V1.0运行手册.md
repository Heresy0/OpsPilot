# OpsPilot V1.0 单机运行手册

[开发计划与验收范围](../plans/OpsPilot-V1.0开发计划.md) · [服务登记与预检](../../README_LOCAL.md#服务登记模板与免费预检) · [Windows 常驻实例与 SOPilot 同步](../../README_LOCAL.md#常驻实例)

本文用于新建单机实例。若 Windows 主机已通过登录任务接管 5174 和 8091 端口，使用 `scripts/opspilot_site.py status` 检查现有实例，避免重复安装。

## 先跑隔离验证

在仓库根目录使用已安装依赖的虚拟环境、Go 1.25 以上、Node.js、Docker Desktop。前端依赖按 `front/agent_front/package-lock.json` 安装。演练使用 `postgres:16-alpine`、`prom/prometheus:v3.14.0` 和 `prom/alertmanager:v0.34.1`。加 `--checks` 后数据库换成 `pgvector/pgvector:0.8.7-pg16-bookworm`。使用本机缓存的镜像，需要 Docker Desktop 能从容器通过 `host.docker.internal` 访问本机回环端口。

```powershell
npm.cmd --prefix front/agent_front run build
.\.venv\Scripts\python.exe scripts/rehearse_v1.py --checks
```

只做免费双服务演练时省略 `--checks`，快速复测队列与数据库可改用 `--queue-tests`。每次使用临时端口、独立数据库、随机凭据和独立测试身份。检查结果保存在 `output/opspilot-v1-日期-时间/`。先读 `summary.json` 中的模式、状态和用量，再阅读 `report.json` 中的原始证据、查询失败和引用。故障端点、进程和容器退出时清理。若要查看页面，可为本次进程设置 32 字符以上的临时 `QA_INSPECT_BEARER`，再加 `--inspect 300`，在控制台显示的地址登录。该身份只有隔离 Worker 的权限。

免费演练会对两库分别备份，恢复至同一临时核对库，检查派发 ID 和工单 ID 的对应关系。模拟进程中断恢复后，再以 checkout 值班员身份重复提交同一人工排队请求。可用 `restored_ticket_links`、`retained_dispatch_id` 和 `checkout_manual_offline` 核对。单次排队等待时间 `queue_wait_ms` 从任务入库算到运行记录创建，含派发回执核对和准入时间。

`--live-once` 会使用已配置的真实模型。每次启动该命令都可能产生新费用，需单独授权。一次演练只有 Worker 规则获准发起一次诊断，最多 8 次模型调用和 12 次工具调用，凭据不会写入验收摘要。重复运行命令会生成新环境，不能用于重试先前付费请求。默认免费演练用固定适配器，报告的 live 模式表示走真实数据源流程，是否实际使用外部模型以摘要中的 mode 为准。`outcome=passed` 表示链路、用量上限和证据引用通过检查。判断业务恢复和根因时还需要核对独立业务观测，并记录人工意见。

## 常驻实例准备

1. 分别准备工作台数据库和控制服务数据库。设置 `POSTGRES_DSN`、`OPSPILOT_CONTROL_DSN`，生产部署按不同账号授予各自库所需权限。现有库先备份。首次初始化需要迁移权限，工作台按 `app/storage/migrations` 更新到版本 5。控制库先执行 `control/schema.sql` 再执行 `control/v2.sql`，已在版本 1 的库只需补后者。若使用运行进程自动迁移，启动时会检查版本。不要把仅允许版本 1 的旧接收器直接连到版本 2 库。
2. 设置服务端 `INCIDENT_AUTH_FILE` 和 `INCIDENT_SERVICES_FILE`，均为绝对路径。认证文件使用现有 principals 格式，保存令牌 SHA-256 摘要。服务登记文件可从原 JSON 导入。模型配置沿用已有配置文件和环境变量。
3. 在进程环境中设置 `OPSPILOT_HOME`（默认仓库下 tmp/opspilot-v1）、`OPSPILOT_PORT=15175` 和 `OPSPILOT_CONTROL_ADDR=127.0.0.1:18092`。同时设置 `OPSPILOT_BRIDGE_URL=http://127.0.0.1:15175`。监听地址只允许本机回环。可选指定已存在的 `OPSPILOT_DB_CONTAINER`，启动时执行 docker start 并检查两条数据库连接，停服不关闭共享数据库。端口和制品目录在脚本加载时确定，请在运行命令前设置。
4. 设置 `OPSPILOT_ROUTES_FILE` 指向下列格式的 JSON。每条路由由独立凭据选中，再按标签过滤。Alertmanager 为每个目标服务配置一个 receiver，使用该路由 ALERT_TOKEN，向同一地址 `/api/v1/webhooks/alertmanager` 发送含恢复事件的通知。未指定路由文件时可继续使用原单服务配置。

```json
{
  "routes": [
    {"source":"tokyo","tenant_id":"team","owner":"alice","service":"worker","environment":"staging","version":"v1","prefix":"WORKER_","label_service":"worker","label_environment":"staging","rules":["WorkerDown","WorkerLag"],"jobs":["index-worker"]},
    {"source":"local","tenant_id":"team","owner":"bob","service":"checkout","environment":"staging","version":"v2","prefix":"CHECKOUT_","label_service":"checkout","label_environment":"staging","rules":["CheckoutErrors"]}
  ]
}
```

为每个前缀注入独立的 `ALERT_TOKEN`、`ALERT_READ_TOKEN`、`BRIDGE_TOKEN`、`DEPLOYMENT_TOKEN`、`DEPLOYMENT_READ_TOKEN` 和可选 `RETRY_TOKEN`，例如 `WORKER_BRIDGE_TOKEN`。使用至少 32 字符的独立随机 ASCII 凭据，禁止复用。服务名、环境、租户、归属、版本、来源和读取凭据必须与服务登记一致。身份迁移用新的 source。版本切换时可在路由中列出 `"previous_versions":["v1"]`，保留在途旧版告警的建单能力，旧版工单不启动新版本的自动取证。所有旧任务交付后再移除旧版本。

```json
{
  "services": [
    {"tenant_id":"team","users":["alice"],"service":"worker","environment":"staging","version":"v1",
     "observations":{"alerts":{"url":"http://127.0.0.1:18092","source":"tokyo","owner":"alice","authorization_env":"WORKER_ALERT_READ_TOKEN","retry_env":"WORKER_RETRY_TOKEN"},
     "deployments":{"url":"http://127.0.0.1:18092","authorization_env":"WORKER_DEPLOYMENT_READ_TOKEN"},
     "prometheus":{"url":"http://127.0.0.1:9090"},
     "metrics":{"worker_up":{"query":"max(up{job=\"index-worker\"})","unit":"targets","freshness_query":"time()-max(timestamp(up{job=\"index-worker\"}))"}}}},
    {"tenant_id":"team","users":["bob"],"service":"checkout","environment":"staging","version":"v2",
     "observations":{"alerts":{"url":"http://127.0.0.1:18092","source":"local","owner":"bob","authorization_env":"CHECKOUT_ALERT_READ_TOKEN","retry_env":"CHECKOUT_RETRY_TOKEN"}}}
  ]
}
```

工作台的服务目录支持创建只含元数据的服务、编辑版本、检查已接入的数据源和停用。带告警或修复授权的服务需要同步修改文件才能切换版本。服务端限制读写范围，网页不能配置任意 URL、凭据来源或执行命令。停用后不再向该服务派发新工单，Go 留存通知并重试。若要停止接收，同时更新 Alertmanager 的路由。更新前先在独立目录加载候选配置和检查路由，配置错误时保持原进程运行，重新启动前还原文件。已有工单与诊断不会随登记删除。

## 诊断队列与自动化

统一入口启用 PostgreSQL 队列、进程内工作线程和检查点。每对数据库运行一个 Python 后端进程。多服务可共用实例。默认总并发 2、单服务并发 1、最多等待 100，分别通过 `INCIDENT_MAX_CONCURRENCY`、`OPSPILOT_SERVICE_CONCURRENCY` 和 `OPSPILOT_MAX_PENDING` 调整。严重度每提高一级相当于提前等待两分钟。排队任务可取消，运行中任务在下一次外部调用前检查取消，已产生的模型用量不能撤销。运行结果不明确时先查看调用账本，不自动重复扣费。

自动化默认未授权。显式设置 `OPSPILOT_AUTOMATION_FILE` 读取 JSON 数组。以下示例故意已过期。请核实目标服务、模型账户、费用额度和有效期后再启用。

```json
[{"tenant_id":"team","owner":"alice","service":"worker","environment":"staging","rule":"WorkerDown","severities":["high","critical"],"expires_at":"2026-01-01T00:00:00Z","cooldown_seconds":600,"daily_calls":24,"model_budget":8,"tool_budget":12}]
```

- 每条规则按 UTC 自然日保守预留整次调用上限。排队取消或准入前跳过会归还额度，已执行任务保留预留值。预算按调用次数计算，模型供应商的金额另行核算。手动诊断使用工单上单独确认的预算。
- 认领前复核告警实例、派发回执、授权时限、严重度和工单修订。工作台可暂停整个服务的自动诊断，已运行的任务需另行取消。未授权、已恢复或超限的任务记录原因。自动化只读，不自动修复或结案。
- 指标新鲜度查询应返回以秒为单位的样本年龄。已登记时年龄超过 120 秒的结果不作为当前证据。未登记时无法证明样本新鲜度。采集失败只说明监控端点无法正常采集，需独立核实业务状态。

## 启动、检查与回退

```powershell
.\.venv\Scripts\python.exe scripts/opspilot.py build
.\.venv\Scripts\python.exe scripts/opspilot.py check
.\.venv\Scripts\python.exe scripts/opspilot.py up
```

up 在前台监督进程，出现退出会自动拉起，单进程累计重启超过 5 次则停止，防止持续重启。另一个终端中使用相同的 OPSPILOT_HOME 执行管理命令。

```powershell
.\.venv\Scripts\python.exe scripts/opspilot.py status
.\.venv\Scripts\python.exe scripts/opspilot.py down
.\.venv\Scripts\python.exe scripts/opspilot.py rollback
.\.venv\Scripts\python.exe scripts/opspilot.py up
```

- status 返回版本摘要、进程、重启次数、实际端口和不可用组件。两个服务均提供 `/readyz`。工作台 `/metrics` 需要 operator 令牌，控制服务 `/metrics` 使用告警读取令牌。派发失败率用同一时间段的失败次数增量除以尝试次数增量，分母为零时记为无样本。
- 查看实例目录下的 control.log、web.log 及 logs/incident.log。应用日志滚动留存，监督进程在子进程启动时检查输出文件大小。不要在日志和验收文件中保存令牌或数据库连接串。
- 发布前暂停自动化，核对在途派发和诊断任务，备份两库及配置。build 保存 Go、前端、Python 与案例快照，rollback 在停服状态切换到上一包。Python 虚拟环境、配置文件和数据库不随制品指针回退。跨不兼容版本时需单独恢复匹配的数据库备份并检查工单数、队列状态和运行记录。

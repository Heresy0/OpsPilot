# Windows 本地运行

[返回项目首页](README.md) · [单机部署](https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.0运行手册.md) · [V1.1 站点配置](https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.1运行手册.md#8-windows-站点配置) · [开发协作](AGENTS.md)

所有命令均从仓库根目录运行。先确认本机是否已有常驻实例。如果只想看报告，用 [免费离线案例](README.md#快速体验) 即可。

## 常驻实例

在已经部署过 OpsPilot 的 Windows 主机上，从仓库根目录使用 [ops.ps1](ops.ps1)。两套站点的 JSON 配置分别放在 `config/sopilot/` 和 `config/docpilot/`，见[配置文件索引](config/README.md)。

```powershell
.\ops.ps1                  # 查看已安装站点的心跳和地址
.\ops.ps1 check            # 校验下次启动使用的配置，不启动服务
.\ops.ps1 up sopilot       # 通过原有 Windows 登录任务启动常驻站点
.\ops.ps1 up docpilot      # 通过本机 workbench.py 启动独立工作台和隧道
```

查看和校验都可指定单个站点，如 `.\ops.ps1 check docpilot`。启停必须指定站点。启动命令返回后再运行 `.\ops.ps1` 确认 `ready`。维护前先核对待派发、排队和诊断状态，再按需执行 `.\ops.ps1 down sopilot` 或 `.\ops.ps1 down docpilot`。SOPilot 重新启动前需等登录任务回到 Ready。

新检出的仓库不含站点密钥、登录任务或 DocPilot 的本机启动器。首次安装见[常驻实例准备](https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.0运行手册.md#常驻实例准备)和[独立工作台准备](deploy/cloud/README.md#ssh-与-windows-工作台)。

| 入口 | 检查内容 |
| --- | --- |
| [工作台](http://127.0.0.1:5174/) · [告警中心](http://127.0.0.1:5174/#/alerts) · [诊断队列](http://127.0.0.1:5174/#/operations) | 使用已有 operator 身份，核对服务登记、派发状态及原工单 |
| [后端就绪检查](http://127.0.0.1:5174/readyz) · [控制服务就绪检查](http://127.0.0.1:8091/readyz) | 验证本机组件。上游连接另看 `relay.json` 的 `state`、`last_success`、`healthy_rules` |
| [DocPilot 工作台](http://127.0.0.1:15175/) | 独立工作台和隧道的进程状态见 `tmp/opspilot-docpilot/status.json` |
| `tmp/opspilot-startup.log` 和 `tmp/opspilot-v1/` | 排查启动和各进程日志。运行目录还保存制品、转发进度和备份，请保留 |

[登录启动脚本](scripts/start_opspilot_local.ps1) 检测到 `tmp/opspilot-v1/enabled` 后启动 [SOPilot 站点入口](scripts/opspilot_site.py)。用 `.\.venv\Scripts\python.exe scripts/opspilot_site.py status` 查看详细心跳和同步进度。

### V1.1 常驻观察模式

当前安装通过 [Redis 独立容器](docker-compose.observer.yml) 观察热点，绑定 `127.0.0.1:16379`。批写已开启，派发池有 2 个 Worker。工作台只显示预计配额，接收器不按 Redis 结果延后交付。变更开关、重新绑定制品和故障回退见 [Windows 站点配置](https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.1运行手册.md#8-windows-站点配置)。

```powershell
.\ops.ps1 check sopilot
docker compose -f docker-compose.observer.yml ps
Invoke-RestMethod -Uri 'http://127.0.0.1:8091/readyz'
```

启动后先看到 `hotspots=warming`。统计收齐 12 个五秒桶时进入 `ready`。在告警中心检查所选服务和环境、页面上的“仅观察”及采样时间。若显示“平稳”且计数为 0，同时核对同步进程心跳和上游规则健康。没有新通知时无需人为触发故障。

### 东京 SOPilot 只读观测

[同步进程](scripts/sopilot_relay.py) 使用已有 SSH 配置管理本机转发。Prometheus、Alertmanager 和 Loki 分别使用回环端口 19090、19093、13100。保持这些端口专用。不要同时启动独立隧道脚本。正常轮询结束后等待 15 秒，断网、关机和两轮之间的短暂告警可能导致漏采。

同步程序只为符合登记条件的活动告警建单。告警在上游消失后，还需看到同一规则两次不同的健康、非活动评估才同步恢复。恢复时间取本机确认时刻，业务状态需另行核实。

需要核对正式数据源且已有只读访问权限时，使用运行中实例的登记副本。

```powershell
.\.venv\Scripts\python.exe scripts/probe_registered_service.py --services-file config/sopilot/services.json --service sopilot-tokyo --environment production --minutes 1440 --output output/sopilot-tokyo-observability.json
```

探针核对三个工作区的 HTTPS 就绪端点、最近 5 分钟内的指标样本和指定窗口里的已登记日志。查看 `checks`、`validated_references` 和 `gaps`。空日志、未配置的业务数据源和检查范围限制均会保留。只读探针不调用模型、不创建工单、不执行修复。

## 首次准备

下文用于独立开发环境。已有常驻实例时请另配数据库和端口，避免在同一库初始化或启动第二个后端。开发服务器默认使用 5174，若已占用，可用 `npm.cmd --prefix front/agent_front run dev -- --host 127.0.0.1 --port 5175 --strictPort` 指定其他端口。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
npm.cmd --prefix front/agent_front ci
if (-not (Test-Path -LiteralPath '.env')) { Copy-Item -LiteralPath '.env.example' -Destination '.env' }
.\.venv\Scripts\python.exe scripts/setup_demo_auth.py
```

`setup_demo_auth.py` 在首次运行时生成服务端身份摘要 `.auth.local.json` 和本机登录文件 `.demo-credentials.local.json`，已有文件会保留。登录时复制对应身份的 `token` 到工作台。只在本机保存凭据，避免写入源码、日志和提交记录。

| 配置 | 说明 |
| --- | --- |
| `POSTGRES_DSN` | 开发用 PostgreSQL。普通后端只需要工单库，完整 V1.0 另有独立控制库 |
| `INCIDENT_SERVICES_FILE` | 服务、版本、可见用户、观测源的登记文件 |
| `INCIDENT_CHECKPOINT_MODE` | 开发默认关闭。配置 `postgres_v1` 可为新运行启用[检查点恢复](examples/checkpoint-recovery.md) |
| `MODEL`、`MODEL_BASE_URL`、`MODEL_EXTRA_BODY` | 模型与 OpenAI 兼容接口参数 |
| `MODEL_API_KEY` 或 `DASHSCOPE_API_KEY` | 真实模型调用凭据，免费案例无需配置 |
| `PORT`、`INCIDENT_API_TARGET` | Python 端口与 Vite 代理目标 |

通常进程环境变量优先于根目录 `.env`，随后回退至 `config.json` 和代码默认值。`local_run.py` 会先用 `.env.local` 覆盖进程中的同名变量。修改后需重启对应开发进程。

## 持久化后端

新开发环境可使用[本地 Compose](docker-compose.local.yml) 的 PostgreSQL 16。它使用 `it-incident-local` 项目和 5434 端口。**已有常驻实例或自备数据库时跳过 Compose 命令**，确认 `POSTGRES_DSN` 指向独立开发库再继续。

```powershell
docker compose -f docker-compose.local.yml up -d --wait --wait-timeout 300 postgres
.\.venv\Scripts\python.exe local_run.py check
.\.venv\Scripts\python.exe local_run.py init
.\.venv\Scripts\python.exe local_run.py backend
```

另开终端启动 Vite。

```powershell
.\.venv\Scripts\python.exe local_run.py frontend
```

默认[开发工作台](http://127.0.0.1:5174/) 通过代理访问[后端接口文档](http://127.0.0.1:8003/docs)。运行事件可通过 `GET /api/v1/runs/{run_id}/events` 订阅，断线后按 `after_seq` 或 `Last-Event-ID` 继续。前后端可分别用 Ctrl+C 停止。仅在确认本次独占开发数据库时使用 `docker compose -f docker-compose.local.yml stop postgres`。

## 服务登记模板与免费预检

工作台能登记服务元数据和管理启停。确定数据源、固定查询和凭据引用时使用服务端配置。以下命令在 `output/` 生成独立模板，目标已存在时不会覆盖。把示例租户和用户换为登录身份对应的值。

```powershell
.\.venv\Scripts\python.exe scripts/register_service.py template --profile generic --service example-api --tenant example_tenant --user example_operator --environment staging --version v1 --output output/service-registration/new-service.template.json
.\.venv\Scripts\python.exe scripts/register_service.py check --file output/service-registration/new-service.template.json --json
```

- `generic` 提供通用指标和日志。`enterprise` 使用[索引 Worker 示例](examples/services.enterprise.example.json)。`enterprise-api`、`postgres`、`redis` 参考[多组件示例](examples/services.enterprise-stack.example.json)。
- 用 `--prometheus-url` 和 `--loki-url` 指定基础地址，核对查询里的环境、服务名和 job。`--user` 可重复，`--owner-team` 可选。凭据只登记环境变量名称。
- 离线预检核验字段、重复范围、日志映射和指标引用。退出码 0 表示结构有效，1 表示文件或配置无效，2 表示命令参数有误。上述通用模板未填写负责人和手册，预检会给出两条 `CHANNEL_EMPTY` 提示。通过预检后仍需实际验证数据源。
- 调整模板并核实权限后，用下方命令只读试连。确认报告符合预期后将目标记录加入 `INCIDENT_SERVICES_FILE` 所指文件的 `services` 数组，保留其他登记并重启对应实例。

```powershell
.\.venv\Scripts\python.exe scripts/probe_registered_service.py --services-file output/service-registration/new-service.template.json --service example-api --environment staging --minutes 60
```

登记文件中的租户和用户必须与本机 operator 匹配。多个身份时可指定 `--tenant`、`--user`。试连默认输出 `output/registered-service-probe.json`。退出码 0 表示本轮检查通过，1 表示无法开始，2 表示存在缺口。该探针默认最多核对前 7 项登记指标。

## 日志和指标

应用默认写入 `logs/incident.log`，单文件约 2 MB，保留 3 份轮转备份，可用 `INCIDENT_LOG_DIR` 指定目录。`GET /metrics` 返回 Prometheus 格式的指标。工作台需要 operator 令牌，控制服务使用告警读取令牌。进程内计数会随重启清零，队列和工单状态保存在 PostgreSQL。

排障手册可先预览切分，确认向量化费用后再导入。使用 pgvector 时，参阅[手册检索与迁移说明](examples/runbook-rag.md)。检查工单范围内的指标与图表，参阅[前端配置](front/agent_front/README.md)。

## 只读诊断与人工核查

`purpose=status_check` 用于复核指定观测。`purpose=diagnosis` 用于调查原因和处理建议。遇到 `partial` 或 `needs_information`，核查缺失来源，必要时[补充信息并发起关联诊断](examples/followup-diagnosis.md)。模型复核无法替代业务验证。

值班员在平台外执行必要的操作。核实业务恢复后，由工单所属 operator 记录已确认原因和处理结果，保存为历史经验。

### 从含修复模块的旧版升级

1. 切换前停用旧的 Worker 规则转发，保留 Go 告警接收路径。在旧版本上核对在途操作，人工确认结果，备份工单库。新版本不会接管、重放或撤销任何外部操作。
2. 删除服务登记中的非空 `repairs` 目标，使用 `scripts/register_service.py check` 离线预检。旧的空对象仍兼容，已有只读服务绑定的指纹保持不变。清理旧开关 `OPSPILOT_REPAIRS_ENABLED`、`INCIDENT_WORKER_RULE` 和专用令牌，不再向工作台提供容器操作凭据。
3. 同步更新工作台与后端。原修复记录、审批、执行和规则接口均已移除。迁移 `002_repairs.sql` 与旧表 `incident_repairs` 保留，历史记录需通过授权的数据库访问查阅。工单、诊断报告、证据与结案记录仍可从工作台查询。

## 免费回归

日常验证命令、数据库隔离与 CI 范围见 [AGENTS.md](AGENTS.md#验证)。完整告警接入使用 [V1.0 隔离演练](https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/docs/runbooks/OpsPilot-V1.0运行手册.md#先跑隔离验证)。

## 显式真实模型调用

仅在已经确定案例、调用预算和付费范围后使用 `--live`。CLI 读取 `INCIDENT_BEARER_TOKEN` 及模型配置。示例限制为最多 16 次模型调用、8 次工具调用。

```powershell
.\.venv\Scripts\python.exe main.py --live --case case_003 --model-budget 16 --tool-budget 8 --output output/incident-live
```

复核结果时区分模型调用数、工具调用数、供应商计费和最终业务状态。供应商未返回的费用保留未知。

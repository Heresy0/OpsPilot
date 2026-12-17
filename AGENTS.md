# OpsPilot 仓库协作指南

本文件适用于仓库根目录及其子目录。先读 [README](README.md) 了解平台流程。部署、恢复和真实模型演练的具体步骤见 [V1.0 运行手册](OpsPilot-V1.0运行手册.md)。

## 开始工作

- 先看 `git status -sb`、`git diff` 和 `git diff --cached`。保留用户已有改动，按任务范围选择要提交的文件。
- 从仓库根目录运行命令。Windows 使用 `.\.venv\Scripts\python.exe`，Linux 使用对应虚拟环境的 `python`。Python 3.12 的依赖见 `requirements.txt`，MCP 另用 `requirements-mcp.txt`。Go 模块在 `control/`，前端锁文件在 `front/agent_front/`。
- 发现 `tmp/opspilot-v1/enabled` 时，先运行 `.\.venv\Scripts\python.exe scripts/opspilot_site.py status`。该安装使用工作台 5174、接收器 8091 和独立的服务登记副本。日常开发使用隔离资源，避免占用这些端口或让两个后端同时管理同一工单库。
- 平台版本 V1.0 使用 `autonomous_v2` 诊断引擎。优先沿用现有 FastAPI、Go、PostgreSQL 和 Vue 3 实现。用户界面、操作提示和项目说明使用中文，接口字段、状态码和命令保留原名。

## 按改动定位

| 任务 | 主要入口 | 对应测试 |
| --- | --- | --- |
| 接收告警、路由、发布记录、派发重试 | `control/`、`app/api/control_bridge.py`、`app/api/alerts.py` | `control/*_test.go`、`tests/api/test_control_bridge.py`、`tests/api/test_alerts.py` |
| 服务登记、自动授权和队列 | `app/providers/operations.py`、`app/api/operations.py`、`app/workflow/queueing.py`、`app/storage/queue.py` | `tests/api/test_operations.py`、`tests/storage/test_operations.py` |
| 诊断、证据、调用预算与恢复 | `app/workflow/v2/`、`app/providers/`、`app/tools/`、`app/evidence/`、`app/runtime/`、`app/storage/` | `tests/workflow/`、`tests/tools/`、`tests/storage/` |
| 修复、审批与执行 | `app/repairs/`、`app/api/repairs.py`、`app/api/rule_path.py` | `tests/workflow/test_worker_rule_path.py`、`tests/storage/test_v2_manual_repair.py` |
| 工作台 | `front/agent_front/src/` 下的 `App.vue`、`IncidentPanel.vue`、`AlertPanel.vue`、`OperationsPanel.vue` | 类型检查、生产构建，涉及交互时验证实际页面 |
| 启停、隔离演练和东京同步 | `scripts/opspilot.py`、`scripts/rehearse_v1.py`、`scripts/opspilot_site.py`、`scripts/sopilot_relay.py` | `tests/tools/test_sopilot_relay.py`、隔离演练 |

## 变更时保持的行为

1. 告警以来源、服务、环境、指纹和触发时间标识实例。重试沿用原派发 ID，恢复先到不创建新工单。跨 Go 和 Python 修改契约时，同时检查两端的鉴权、时间精度和幂等测试。
2. 从服务端身份和登记配置取得租户、用户、数据源和可执行目标。前端和模型只提交允许的参数。新增入口要覆盖越权、重复提交和上游失败。
3. 保留模型与工具预算、检查点、证据引用和信息缺口。外部响应未知时保留调用账本，先核查再决定是否重试。采集失败、业务故障、根因确认和人工结案分别判断。
4. 自动诊断只读，真实修复走登记、审批、显式执行和恢复验证。预发 Worker 规则有独立的授权范围。任务涉及付费模型、向量化、部署或真实服务写入时，按已获授权的对象、次数和预算执行。普通开发使用免费路径。
5. 数据库结构有变更时检查两条迁移链。工单库见 `app/storage/migrations/` 与 `app/storage/runs.py`，控制库见 `control/schema.sql`、`control/v2.sql` 和 `control/store.go`。保留旧迁移，验证新库初始化与旧库升级。
6. `app/runtime/version.py` 按应用源码字节生成版本指纹。运行检查点恢复测试时避免同时改写 `app/`。`archive/`、冻结案例和评估结果有哈希或换行约束，尊重 `.gitattributes`，避免全仓格式化或批量换行转换。

## 验证

先跑关联测试，再按影响范围扩大。以下示例适用于已安装依赖的 Windows 环境。完整 CI 配置见 [checks.yml](.github/workflows/checks.yml)。

```powershell
$env:PYTHONPATH = (Resolve-Path -LiteralPath 'app').Path
$env:PYTHONUTF8 = '1'
.\.venv\Scripts\python.exe -m unittest tests.api.test_operations tests.api.test_alerts tests.tools.test_sopilot_relay tests.tools.test_v1_observations -v
.\.venv\Scripts\python.exe main.py --fake --case case_001 --output output/v2-demo
.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -p 'test_*.py'
go -C control vet ./...
go -C control test -count=1 ./...
npm.cmd --prefix front/agent_front run build
```

- 新检出时先安装依赖。`npm.cmd --prefix front/agent_front ci` 会重建该项目的 `node_modules`。修改 MCP 时追加 `python -m unittest tests.tools.test_mcp_server -v`。
- 数据库集成测试涉及建表、并发和清理数据。`INCIDENT_TEST_POSTGRES_DSN`、`INCIDENT_TEST_RUNBOOK_DSN`、`OPSPILOT_CONTROL_TEST_DSN` 仅指向独立的 `*_test` 库。未提供时部分测试跳过，报告中列清跳过项。
- Docker Desktop 和缓存镜像就绪后，`.\.venv\Scripts\python.exe scripts/rehearse_v1.py --queue-tests` 运行队列专项和双服务演练。`--checks` 增加检查点与 pgvector 等测试。默认使用免费适配器，`--live-once` 会触发真实付费诊断。
- 修改工作台时检查加载、空数据、异常、权限和重复点击。核对告警、队列与工单使用同一关联 ID。可在隔离演练中使用 `--inspect`，详见运行手册。

## 交付

- `tmp/opspilot-v1/` 存有常驻制品、备份、令牌和同步进度。保留该目录。`.env`、`*.local.json`、数据库转储、原始日志以及 `output/` 留在本机。文档中的演示值使用占位符。
- 新增文件先检查 `git status --short -uall` 和 `git check-ignore -v`。`docs/` 和 `examples/` 下部分新增文件默认被忽略，文档链接应指向能随仓库检出的文件。
- 提交前检查 `git diff --check`、`git diff --cached --check` 和暂存文件清单。说明改动、验证范围、跳过项和运行风险。源码提交、部署切换和远端发布分别记录。

# 将现有只读工具作为 MCP 服务使用

项目提供独立的本地 **stdio MCP 服务**。MCP 适配层复用 `ToolExecutor`、参数契约和观测 Provider，保留身份及范围校验、来源脱敏、结果截断、证据哈希与字段级引用。原有 CLI、HTTP API 和 LangGraph 调查流程继续使用相同的工具实现。

## 安装与免费体验

在仓库根目录执行：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-mcp.txt
.\.venv\Scripts\python.exe mcp_server.py --demo --case case_001
```

该进程等待 MCP 客户端通过 stdin/stdout 发送请求。stdout 专用于 JSON-RPC，日志写入 stderr。演示数据来自合成案例，无需模型 Key、数据库、Docker 或访问令牌。通过 `--case` 选择当前身份可见的合成案例，案例目录限制与原有 Provider 一致。

在仓库中也可执行 `pip install -e ".[mcp]"`，随后使用 `incident-mcp --demo --case case_001`；editable 安装保留对仓库合成数据和本地配置的路径引用。MCP SDK 锁定为 `1.30.0`，使用官方 SDK 的 [v1 低层服务 API](https://py.sdk.modelcontextprotocol.io/v1/low-level-server/)。未安装可选依赖的普通后端无需加载 MCP SDK。

## 客户端配置

支持 `mcpServers` 配置的客户端可添加以下服务。将两处 `C:/path/to/OpsPilot` 替换为仓库在本机的绝对路径，客户端会自行启动子进程。

```json
{
  "mcpServers": {
    "it-incident-tools": {
      "command": "C:/path/to/OpsPilot/.venv/Scripts/python.exe",
      "args": [
        "C:/path/to/OpsPilot/mcp_server.py",
        "--demo",
        "--case",
        "case_001"
      ],
      "env": {
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

服务启动后，客户端可读取 `incident://scope` 资源，获得固定的服务、环境、版本、依赖别名、允许的时间范围和公开能力说明。相同范围也包含在初始化说明及工具描述中。

| 工具 | 输入用途 |
| --- | --- |
| `get_service_metrics` | 时间窗口、已登记指标及采样粒度 |
| `get_service_logs` | 时间窗口、已登记日志类别及可选精确过滤条件 |
| `get_recent_changes` | 时间窗口及可选变更类别 |
| `get_service_owner` | 当前服务或已授权依赖的别名 |
| `search_runbooks` | 查询词及可选类别 |
| `search_incidents` | 症状、可选错误码和版本 |

例如，演示案例 `case_001` 可以这样调用指标工具：

```json
{
  "start": "2026-09-14T09:50:00Z",
  "end": "2026-09-14T10:20:00Z",
  "metrics": ["db_cpu"],
  "granularity": "1m"
}
```

输入 Schema 直接来自现有工具契约。结果同时提供 `structuredContent` 和 JSON 文本，内容为原有 `ToolResult`：`status`、`evidence`、`truncated`、`error`、`sample_order`。`status=error` 同时设置 MCP `isError=true`；`empty` 为成功查空，不能解释为服务健康。证据包含来源、数据版本、哈希和引用选项。

## 已登记的真实服务

真实服务模式使用现有身份配置及服务登记。先按[本地运行说明](../README_LOCAL.md)准备 `.auth.local.json` 和服务登记文件，再从仓库根目录执行。若使用其他登记文件，将命令中的 `services.local.json` 替换为对应路径。

```powershell
$env:INCIDENT_BEARER_TOKEN='<已登记身份的访问令牌>'
$env:INCIDENT_SERVICES_FILE = (Resolve-Path -LiteralPath .\services.local.json).Path
.\.venv\Scripts\python.exe mcp_server.py --registered `
  --service '<已登记服务名>' `
  --environment staging `
  --service-version '<已登记版本>' `
  --start '2026-10-30T09:00:00+08:00' `
  --end '2026-10-30T09:30:00+08:00'
```

该模式读取项目根目录的 `.env`，保留显式进程环境变量；通过 `INCIDENT_AUTH_FILE` 可指定现有身份文件。身份由令牌解析，服务登记仍限制租户、用户、服务、环境和版本。启动时校验范围，时间必须带时区且最长 24 小时。登记文件路径建议使用绝对路径，避免客户端工作目录不同。

一个 stdio 进程绑定一个身份和调查范围；更换身份或范围需重新启动进程。服务仅供有权启动该本地进程的 MCP 客户端使用。当前适配器仅提供 stdio；远程、多用户 HTTP 接入需要另行实现逐请求认证和部署控制。

未配置 Prometheus 或 Loki 时，对应指标或日志工具不出现在工具列表中；调用时仍校验已登记指标和日志类别。观测端点、查询模板和凭据不进入能力描述。真实来源沿用原有 Provider；`search_incidents` 查询登记的事故数据，本入口没有连接 Web 工单数据库的个人确认历史。配置 pgvector RAG 后，手册查询沿用已有数据库、向量索引和 embedding 服务，可能产生向量接口费用。

## 预算与验证

每次 MCP 工具调用创建独立 `RunContext` 和执行器：最多 2 次工具尝试、2 次模型类调用额度（用于 RAG 查询向量的有限重试），时间预算 30 秒；沿用 Provider 的超时及有限重试。时间预算在调用边界检查，不是可强制中断所有同步 I/O 的硬超时。普通观测工具不调用诊断模型。

去重和证据目录的生命周期是**单次 MCP 调用**。重复的 MCP 请求可以重新读取数据；整个调查的调用上限、去重、跨调用证据汇总和报告审阅由宿主负责。原有 LangGraph 调查运行继续使用自己的总预算与账本。MCP 工具读取不会自动生成或持久化完整诊断报告。

运行协议及启动测试：

```powershell
$env:PYTHONPATH='app'
.\.venv\Scripts\python.exe -m unittest tests.tools.test_mcp_server -v
```

测试通过真实 stdio 子进程验证初始化、工具发现、范围资源和六类查询，并验证越权、时间窗口、无效参数、查空、并发隔离、错误脱敏及真实服务令牌校验。GitHub Actions 单独安装可选 MCP 依赖执行这些测试。

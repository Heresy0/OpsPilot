# 告警与事件基准测试

这里集中维护告警负载、故障回放和性能对照。日常回归在 [tests/](../tests/)，诊断质量评估在 [evals/](../evals/README.md)。只想看数据，可先读 [V1.2 隔离验收结果](results/README.md)。

## 先跑一次小样例

从仓库根目录运行，使用已安装依赖的 Python 3.12 虚拟环境和 Go 工具链，先[构建工作台](../README_LOCAL.md)。默认使用 Docker 本地缓存的 `postgres:16-alpine`，观察模式还需要 `redis:8.2.10-alpine`。脚本创建隔离数据库、临时进程和回环端口，结束后回收。无需业务库地址、站点配置或模型密钥。

```powershell
.\.venv\Scripts\python.exe -m benchmarks.alerts.run --scenario smoke --seed 42 --batch-write --workers 2 --mode observe
.\.venv\Scripts\python.exe -m benchmarks.events.run --scenario smoke --seed 42
```

- [告警接入](alerts/run.py)检查批写、派发与 Redis 观察模式。等热点窗口就绪后发送，预期 10 张工单，两库对账无差异。若等待超时，先看本轮目录下的 `warmup.json`。其中 `warming` 表示窗口尚未完整，`degraded` 表示热点统计已降级。
- [事件归组](events/run.py)检查重复通知、阈值建单和恢复。预期 2 个实例、1 个事件、1 张工单。
- 查看终端打印的 `output/opspilot-v11-<编号>/` 或 `output/opspilot-v12-<编号>/`，先读 `summary.json` 的 `outcome`。原始输入、请求耗时和日志留在本机。告警流量报告可通过 `python -m benchmarks.alerts.report <编号>` [离线复核](alerts/report.py)，编号不含目录前缀。

## 正式性能对照

[事件性能对照](events/performance.py)按轮次轮换 V1.1 基线、关闭聚合、开启聚合的顺序，同机串行运行。正式对照要保留 Git 提交 `db0ca11`，并预留足够的时间和磁盘空间。

```powershell
.\.venv\Scripts\python.exe -m benchmarks.events.run --scenario performance --profile all --rounds 3 --seed 42
```

| 负载 | 观察指标 |
| --- | --- |
| `burst` | 每秒 1,000 条告警，分别每批 20 条和单条请求，比较接收 P95 |
| `steady` | 每秒 100 条独立告警，持续 5 分钟，比较建单 P95 |
| `fair` | 先让低流量服务单独运行，再与热点服务混跑，比较建单延迟 |

三组实现 × 五种输入 × 三轮，共 45 个有效轮次。单独选择一个负载可缩短调试时间。只测告警接入可运行 `python -m benchmarks.alerts.run --scenario storm --batch-write --workers 2`。告警入口的 `--baseline` 另用提交 `9aaee1d`。

### 怎么读输出

1. `manifest.json` 记录实际输入文件、源码指纹和基线。`source_sha256` 包含测试工具，`runtime_sha256` 单独标识应用与控制层源码。
2. `rounds.json` 每个对象对应一次尝试。先按 `profile` 和 `cohort` 分组，核对输入哈希和 `valid`。重试前的失败和无效轮也保留。
3. `performance.json` 汇总延迟、积压和建单量。`performance_missed` 表示存在未达到性能目标的轮次，需查看具体组别。确认对账结果后再解读降噪率。

[共享发送器](load.py)按告警条目数调度，批量请求可能包含多条告警。`http_qps` 统计成功请求，`accepted_per_s` 统计成功接收的告警条目。`client_lag_ms` 表示发送端调度延迟，`receiver_ms` 表示成功请求的响应耗时。异步建单另查工单时延和[两库对账](events/audit.py)。

## 其他入口

[事件场景](events/scenarios.py)可按 `--scenario T07` 等编号运行。T01、T03、T12 也需要 `db0ca11`。旧手册中的 `scripts/rehearse_v11.py`、`scripts/v11_report.py`、`scripts/rehearse_v12.py` 和 `scripts/check_v12_upgrade.py` 保留命令行转发，新增逻辑写在本目录。完整矩阵和回退步骤见[运行手册索引](../README.md#文档导航)。

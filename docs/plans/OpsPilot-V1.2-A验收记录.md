# OpsPilot V1.2 A 阶段验收记录

2026-12-20 · [任务书](../tasks/OpsPilot-V1.2-A.md) · [T01](OpsPilot-V1.2开发计划.md#62-验收矩阵)

A 阶段升级两库结构并固定样本。接收、建单和派发仍走 V1.1 路径。本文记录隔离验证结果，常驻站点未切换。

## 1. 共用样本

| 文件 | 用途 |
| --- | --- |
| [inputs.json](../../fixtures/v12/inputs.json) | 服务端路由、登记规则、策略、告警实例和按接收时间排序的通知批次。按 `count` 展开重投。另有已结、待派发和回执丢失的旧记录 |
| [expected.json](../../fixtures/v12/expected.json) | 每一批对应的事件、活动数、总数和新增任务，最终成员集合、旧单重放结果与 V1.1 smoke 摘要 |
| [contracts.json](../../fixtures/v12/contracts.json) | 新旧建单请求与回执、事件列表与详情、成员、时间线、待确认状态、错误与枚举。由 [Go](../../control/v12_test.go)、[Python](../../tests/tools/test_v12_contracts.py) 和 [前端](../../front/agent_front/scripts/check-v12-contracts.mjs) 直接读取 |

**索引异常**　A 首报后重投 20 次，仍只有一个活动实例。B 加入后触发 J1。A 是主实例，B 是建单锚点。两次恢复后 E1 封窗，工单保持 `open`。C 沿用 A 的指纹但有新触发时间，单独进入 E2。D 在路由内登记但没有匹配聚合规则，沿用独立建单 J2。A～D、E1/E2、J1/J2 是测试标注，禁止当作运行时分组输入。该映射供 B、C 阶段实现与对照。

**交付约定**　`PUT /internal/v1/alert-incidents/{incident_id}` 的路径 ID 等于派发 ID。请求体只取样本的 `request`，成功回执只含 `incident_id`。事件请求在原字段上成组增加 `event_id`、`event_revision` 和 `ticket_reason`，建单时固定，重试不附加动态成员或状态。旧请求三个键均省略。样本的 `canonical` 与 `delivery_digest` 从 `db0ca11` 的 Python 生成，按 UTC 保留纳秒、JSON 键排序、无额外空白、UTF-8 编码。[回归测试](../../tests/storage/test_event_migrations.py) 同时核对规范字节与摘要。新请求和事件查询目前仅为样本，接入留给 C 阶段。

**读取约定**　`events`、`members`、`timeline` 使用 `items` 和 `next`，末页的 `next` 为 `null`。事件的 `revision` 是当前修订，`event_revision` 是建单修订。`unconfirmed` 展示 E1 的早期状态，已有 `job_id`，只有回执确认后才显示 `incident_id`。监控状态、派发状态和业务状态分别读取。授权范围外的事件与不存在的事件均返回相同的 404。错误样本的 `status` 表示 HTTP 状态码，`body` 是响应正文。

## 2. 迁移与约束

- [控制库 3](../../control/v3.sql) 在原启动事务和迁移锁内顺序升级。事件按租户、用户、来源、服务、环境、服务版本、策略及策略版本分组。只有 `sealed_at IS NULL` 的同组事件互斥。到期判断和先封窗后开新组由后续写入事务负责。
- 首次写入须在同一事务先插入事件，再插入主成员。提交时校验主实例确属该事件。成员必须与事件同路由、同服务版本，归属身份由路由登记约束。派发锚点须是该事件的成员，原有 `alert_id` 唯一约束保留，非空 `event_id` 也唯一。时间线只追加，引用的实例和任务均须属于本事件。
- [工单库 6](../../app/storage/migrations/006_event_links.sql) 保留原工单，不补建历史关联。工单 ID 唯一，事件 ID 在租户、用户、来源、服务和环境内唯一。服务版本保存在关联行，不能通过换版本为同一事件重复建单。工单 ID 通过本库外键校验。写入关联行时再校验工单租户、用户、服务、环境和版本，不跨库建外键。
- 并发回归曾发现，在旧工单表另加包含 ID 和归属的唯一索引，可能导致原有 `ON CONFLICT (id)` 未处理该索引上的重复键。最终方案保留旧工单表和路由登记表的原索引，只在写入新事件和关联时核对归属。
- 已验证空库、控制库 1→2→3 和 2→3、工单库 5→6、重复启动、版本缺口及未来版本拒绝。分别预建冲突表使 DDL 失败，确认版本和已有数据不变，移除测试冲突后重启成功。迁移测试用临时库，连接用户需有 `CREATEDB`。
- 生产切换仍需按[发布顺序](OpsPilot-V1.2开发计划.md#7-上线与回退)停写、备份并评估大表建索引和锁等待时间。隔离样本未测量生产库迁移耗时。旧 Go 无法打开版本 3，不能只改版本行回退。

## 3. 隔离结果

Windows 11、Python 3.12、PostgreSQL 16、Redis 8.2。使用本机缓存镜像、临时回环端口、一次性测试库和离线适配器。对照及迁移后各自从空库运行 smoke，批写、2 个派发 Worker、`observe`，种子 42。每次 10 个 HTTP 请求，每个请求 10 条通知。

| 路径 | 通知 | 实例 | 派发任务 | 已确认工单 | 未授权自动诊断 | 对账差异 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| V1.1 `db0ca11` | 100 | 10 | 10 | 10 | 10 | 0 |
| 升级前工作树 `bf2c9e0` | 100 | 10 | 10 | 10 | 10 | 0 |
| A 阶段迁移后 | 100 | 10 | 10 | 10 | 10 | 0 |

三次 `outcome=passed`。输入和真值文件以 LF 归一化后 SHA-256 一致，完整摘要保存在 `expected.json` 的 `smoke` 下。

**同库升级与重投**　[升级演练](../../scripts/check_v12_upgrade.py) 关闭 Redis，使用 Git 归档构建 V1.1 读写两端。旧版投递同一批 100 条通知，第一批派发完成后在临时库构造一张修订为 7 的已结工单。代理等 Python 提交后扣住下一份回执，停止旧版。切换时有 6 个已完成任务、1 个已落库、租约未到期的任务和 3 个待派发任务。先启动新版 Python，再启动新版 Go，原样重放 100 条，等待旧租约自然到期。最终 10 个实例、10 个原任务 ID、11 次派发尝试、10 张工单、0 个差异。7 张历史工单的正文、状态、修订和摘要保持不变。原用户仍能读取已结工单，另一用户得到 404。事件和工单关联表均为空。

**补充回归**

- 修正旧工单并发插入的索引冲突后，两个连接池执行 100 轮同 ID 竞争，每轮 8 次存储调用，共 800 次调用，最终 100 张工单。
- 4 个 Go 接收器同时打开版本 1 的隔离库，共享 1 个 Python 工作台。版本记录为 1、2、3，两条路由登记成功。16 条重复通知对应 4 个实例、4 张工单，差异为 0。
- V1.1 `recovery` 检查纳秒级身份、恢复先到、无效批次、回执丢失、人工重试、租约过期、数据库中断和串行回退。共 9 个实例、8 张工单、0 个差异、0 次自动诊断、0 张自动结案。
- Go 静态检查通过。Windows 常规测试 31 项通过。本机 Windows 竞态进程启动时返回 `0xc0000139`，改用 Linux Go 1.26 容器执行 `go test -race`，31 项通过，0 跳过。前端契约测试 3 项通过，类型检查和生产构建通过。
- 完整 Python 回归在临时环境加载 MCP 测试依赖，使用一次性 PostgreSQL 和 pgvector 测试库。823 项通过，0 跳过。

## 4. 复跑

从仓库根目录运行，依赖及镜像见 [V1.1 运行手册](../runbooks/OpsPilot-V1.1运行手册.md#1-先跑一次小规模对账)。同库演练要求本地 Git 中可读取 `db0ca11`。各次演练将原始结果保留在被忽略的 `output/` 目录。V1.1 脚本自身的 `--baseline` 指向 V1.0，本次不使用该参数。

```powershell
$env:PYTHONUTF8 = '1'
$env:PYTHONPATH = (Resolve-Path -LiteralPath app).Path
node --test front/agent_front/scripts/check-v12-contracts.mjs
npm.cmd --prefix front/agent_front run build
go -C control vet ./...
.\.venv\Scripts\python.exe -m unittest tests.tools.test_v12_contracts tests.storage.test_event_migrations.DeliveryContractTests -v
.\.venv\Scripts\python.exe scripts/rehearse_v11.py --scenario smoke --seed 42 --batch-write --workers 2 --mode observe
.\.venv\Scripts\python.exe scripts/check_v12_upgrade.py
.\.venv\Scripts\python.exe scripts/rehearse_v11.py --scenario recovery --seed 42 --batch-write --workers 2 --mode off
```

复跑原版 smoke 时可将历史代码解压到工作树内独立目录，复用已构建的工作台。先确认 Git 历史包含对照提交。

```powershell
$base = Join-Path 'output' ('t01-' + [guid]::NewGuid().ToString('N'))
git archive --format=zip -o "$base.zip" db0ca11 app control scripts config.json
if ($LASTEXITCODE -ne 0) { throw "缺少 V1.1 对照提交或无法写入归档" }
Expand-Archive -LiteralPath "$base.zip" -DestinationPath $base
New-Item -ItemType Directory -Path "$base/front/agent_front"
Copy-Item -Recurse -LiteralPath front/agent_front/dist -Destination "$base/front/agent_front"
.\.venv\Scripts\python.exe "$base/scripts/rehearse_v11.py" --scenario smoke --seed 42 --batch-write --workers 2 --mode observe
```

用现有隔离环境执行两库专项，结束后自动回收测试资源。

```powershell
@'
import subprocess, sys
import psycopg
from scripts.v11.lab import resources, clean_env

with resources(True) as (_, base, redis):
    with psycopg.connect(base + 'postgres', autocommit=True) as db:
        db.execute('CREATE DATABASE control_test')
        db.execute('CREATE DATABASE incident_test')
    env = dict(clean_env(), OPSPILOT_CONTROL_TEST_DSN=base + 'control_test',
               INCIDENT_TEST_POSTGRES_DSN=base + 'incident_test',
               OPSPILOT_REDIS_TEST_URL=f'redis://127.0.0.1:{redis[1]}/15')
    env.pop('OPSPILOT_QUEUE', None)
    subprocess.run(['go', '-C', 'control', 'test', '-count=1', './...'], env=env, check=True)
    subprocess.run([sys.executable, '-m', 'unittest', 'tests.storage.test_event_migrations',
                    'tests.api.test_control_bridge', '-v'], env=env, check=True)
'@ | .\.venv\Scripts\python.exe -
```

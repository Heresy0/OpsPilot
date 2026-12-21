# Python 后端代码导览

[返回项目首页](../README.md) · [Go 告警接收器](../control/README.md) · [工作台](../front/agent_front/README.md)

[app_main.py](app_main.py) 组装 FastAPI 和后台调度器。平台负责工单、权限和任务生命周期，Agent 负责在预算内只读取证、审阅和生成报告。两者运行在同一个 Python 服务中。

## 沿着一张工单读代码

| 业务问题 | 先看哪里 |
| --- | --- |
| Go 重试派发会重复建单吗？ | [接收派发](api/control_bridge.py)校验来源和请求摘要，[工作流服务](workflow/service.py)核对登记范围，[工单存储](storage/incidents.py)按派发 ID 幂等写入。 |
| 为什么工单还没开始诊断？ | [队列调度](workflow/queueing.py)核对授权、告警状态与重试条件，[队列存储](storage/queue.py)负责领取、租约、预算和取消。 |
| 人工诊断和自动诊断在哪里汇合？ | 两条路径都调用 `WorkflowService.start_diagnosis`。[准入](workflow/admission.py)核对请求键与并发容量，关联工单在锁外[冻结事件](workflow/event_context.py)。[执行适配器](workflow/execution.py)按冻结配置启动诊断。 |
| 证据怎样进入报告？ | [工具执行器](tools/executor.py)校验范围并读取登记来源。[证据模块](evidence/)处理引用和可见字段，[事件视图](evidence/events.py)把已冻结的成员转换为观测。 |
| 进程中断后能否继续？ | [恢复入口](workflow/recovery.py)核对源码与策略版本，[调用账本](runtime/journal.py)和[阶段快照](agents/snapshot.py)用于复用已确认结果。源码指纹改变时，旧任务会停止自动恢复，需核查后再决定是否重新诊断。 |
| 谁负责确认恢复？ | 值班员通过[工单接口](api/incidents.py)核查和结案。[修复模块](repairs/)默认关闭，独立于只读诊断。 |

## Agent 的七个阶段

[引擎入口](agents/engine.py)向 [LangGraph](agents/graph.py) 提供阶段操作。命令行和工作台都使用 `autonomous_v2`。引擎标识与平台版本独立。

| 节点 | 实现 |
| --- | --- |
| collect | [自主取证](agents/collection.py)根据已有证据选取下一项只读检查，核对[查询覆盖](tools/task_checks.py)。 |
| diagnose | [生成草稿](agents/diagnosis.py)并按[结构和引用契约](agents/schemas.py)校验。 |
| review | [逐项审阅](agents/review.py)判断证据能否支持命题与核查建议。 |
| challenge | 按条件[质疑已支持的命题](agents/challenge.py)。 |
| rework | [返工策略](agents/rework.py)允许在原预算内补查或修订一轮。 |
| publish | [发布报告](agents/report.py)前核对证据版本和[结果分类](agents/outcome.py)。 |
| finalize | [图的收尾节点](agents/graph.py)合并阶段记录，生成可回放的最终报告。 |

## 其他常用入口

- [共享身份](identity.py)只保存服务端确定的租户、用户和角色。[令牌认证](api/auth.py)和[接口异常转换](api/common.py)在 HTTP 边界完成。
- [HTTP 客户端](providers/http_client.py)限制端点、凭据和响应大小。[观测适配](providers/observations.py)解析指标、日志、变更和就绪状态。数据源使用[统一错误码](providers/errors.py)，[离线观测](providers/fixtures.py)单独维护。
- [模型客户端](agents/models.py)构建角色，[调用封装](agents/inference.py)记录调查和草稿请求，[运行上下文](runtime/context.py)管理预算。[脚本模型](agents/simulation.py)用于免费离线验证。
- [手册检索](knowledge/retrieval.py)、[MCP 服务](incident_mcp/server.py)、[指标](observability/telemetry.py)各有独立入口。测试按场景放在 [tests/](../tests/)。

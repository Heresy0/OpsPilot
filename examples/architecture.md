# 架构与代码导览

[项目首页](../README.md) · [Go 控制服务](../control/README.md) · [模型角色](#当前怎样编排) · [开发与测试](../AGENTS.md#按改动定位)

## 从告警读到结案

平台版本为 V1.1，`autonomous_v2` 是诊断引擎的名称。先跟踪一张工单，再按需要深入模型和存储实现。

| 业务问题 | 建议阅读顺序 |
| --- | --- |
| 谁把告警交给平台？ | [本机同步](../scripts/sopilot_relay.py) → [Go 路由](../control/internal/httpapi/routes.go) → [Webhook](../control/internal/httpapi/server.go)。通用部署也能直接接收 Alertmanager 通知 |
| 重投为什么不重复建单？ | [控制库](../control/internal/postgres/alerts.go) → [派发器](../control/internal/dispatch/dispatch.go) → [建单接口](../app/api/control_bridge.py) → [工单持久化](../app/storage/incidents.py)。派发 ID 对应同一个工单 ID |
| 工单已创建，为什么没有开始诊断？ | [授权与调度](../app/workflow/queueing.py) → [队列](../app/storage/queue.py) → [准入检查](../app/workflow/admission.py)。核对自动授权、排队状态和跳过原因 |
| 如何核查报告？ | [诊断图](../app/agents/graph.py) → [证据引用](../app/evidence/) → [报告页面](../front/agent_front/src/ReportView.vue)。区分采集失败、业务故障和根因判断 |
| 谁能执行修复？ | [服务端开关](../app/repairs/__init__.py)默认关闭。启用后仍需通过[修复接口](../app/api/repairs.py)、[审批和执行](../app/repairs/service.py)及[验证](../app/repairs/verification.py)。业务恢复由值班员核实后结案 |

## 目录职责

| 路径 | 当前职责 |
| --- | --- |
| [control/](../control/README.md) | 告警与发布记录、批写、派发、热点和配额 |
| [monitoring/](../monitoring/) | 告警接收、建单与队列的 Grafana 看板 |
| [Python 代码导览](../app/README.md) | 从告警建单、诊断准入到 Agent 编排和报告交付 |
| [app/api/](../app/api/) | 身份、工单、运行、SSE、手册及修复接口 |
| [app/workflow/](../app/workflow/) | 运行准入、配置冻结、任务执行与存储衔接 |
| [app/agents/](../app/agents/) | 自主调查、诊断条目、逐项审阅、挑战、返工和发布 |
| [app/runtime/](../app/runtime/) | 调用／时间／输入预算、运行上下文、schema 辅助和应用指纹 |
| [app/tools/](../app/tools/) | 本地工具契约、参数与范围校验、去重及查询覆盖台账 |
| [app/providers/](../app/providers/) | 登记的观测与历史来源，以及合成演示来源 |
| [app/evidence/](../app/evidence/) | 证据快照、不可变引用、源事实和引用边界校验 |
| [app/knowledge/](../app/knowledge/) | 手册导入、切块、向量索引与检索 |
| [app/agents/models.py](../app/agents/models.py) | 模型客户端及四个角色的构建；各角色的行为见同目录下的阶段实现 |
| [app/storage/](../app/storage/) | 工单、运行、事件和修复记录的持久化 |
| [app/repairs/](../app/repairs/) | 修复提案、审批、执行前预检、执行器和恢复验证 |
| [front/agent_front/](../front/agent_front/) | Vue 前端，通过 HTTP／SSE 创建、跟踪和回读运行 |
| [scripts/](../scripts/README.md) | 诊断、接入、演示、实验与统计入口 |
| [tests/](../tests/) | 控制逻辑、权限、工具、发布及存储等回归验证 |
| [evals/](../evals/README.md)、[fixtures/](../fixtures/) | 评估协议与结果、Agent 可见观测；答案与输入分离 |

`.venv/`、`build/`、`*.egg-info/`、前端 `dist/` 是环境或生成物；`output/`、日志和本机凭据由 Git 忽略。正在使用的构建产物、账本与数据库仍有运行用途，不能仅因被忽略而删除。

## 当前怎样编排

当前 v2 使用 [LangGraph StateGraph](../app/agents/graph.py)管理阶段流转，节点复用既有 Python 业务操作；旧版诊断链路继续归档。[API 适配器](../app/workflow/execution.py)按冻结配置调用[调查引擎入口](../app/agents/engine.py)，普通后端与统一 CLI 默认使用 `autonomous_v2 / closed_loop`。迁移边界与对照见[迁移说明](langgraph-migration.md)。

```mermaid
flowchart TD
    Ticket[工单与冻结配置] --> Investigate[调查角色逐步选择查询]
    Investigate --> Tools[程序校验并执行登记工具]
    Tools --> Evidence[证据快照与查询台账]
    Evidence --> Investigate
    Investigate --> Diagnose[诊断角色形成有限命题]
    Diagnose --> Review[审阅角色逐项核对]
    Review --> Challenge[按条件质疑已支持命题]
    Challenge --> Decision{当前异议与剩余预算}
    Decision -->|允许一次返工| Rework[补查或修订并重新审阅]
    Rework --> Publish[按当前版本审阅结果发布]
    Decision -->|结束或交接| Publish
    Publish --> Delivery[保存报告并通过 HTTP 与 SSE 交付]
```

| 模型角色 | 负责什么 | 程序保留的控制 |
| --- | --- | --- |
| 调查 `investigation` | 每步选择一个合法查询或结束 | 权限、参数、预算、去重和实际执行 |
| 诊断 `diagnosis` | 根据已取得来源提出有限命题与核查建议 | 源事实生成、引用注册和条目契约 |
| 审阅 `reviewer` | 判断命题的证据支持范围、建议是否适当 | 目标／证据版本绑定、响应校验和发布条件 |
| 质疑 `challenger` | 按条件核对已支持命题是否遗漏来源限制 | 触发条件、总预算与保守降级 |

四个角色可以共用一个底层模型，按流程需要调用。引用合法、审阅通过后，仍需核对实际业务是否受影响。

[检查点恢复](checkpoint-recovery.md)复用同一张七阶段图。PostgreSQL 保存调用准入、阶段快照与响应回执。恢复沿用原预算、证据与审阅版本，最多返工一轮。已有响应只重建本地状态，结果未知时保留扣减并停止重发。[Windows 常驻站点](../scripts/opspilot_site.py)显式启用 PostgreSQL 检查点。

## 自主取证与 RAG

模型通过 JSON 决策选择本地 Tools，当前工具接入不是 MCP。服务登记提供可查询指标、单位、日志类别、字段含义、范围及服务端连接配置；具体取证路径由模型结合工单与返回结果选择，不为每个服务预写故障决策树。

`search_runbooks` 是调查阶段可选工具：经登记的 Provider 接入手册检索，使用查询向量和 pgvector 返回范围内片段。历史事故另有检索入口。手册与历史是线索，不能替代当前观测；检索失败、没有命中或存在相似历史，都不直接证明根因。

查询向量继续占用原模型额度。开启恢复时，它作为工具内部的子调用记账；复用完整工具响应时同时恢复该子调用的扣减和事件，不重新请求向量接口。

## 纠正、返工与报告

结构化输出纠正使用 [RunContext.claim_repair](../app/runtime/context.py)；语义返工使用独立的 [claim_rework](../app/agents/rework.py)。后者最多一轮，共用本次总预算。结论或证据变化后重新审阅，旧批准不能直接继承；只改措辞而没有新观测时仍保留原信息缺口。

[发布逻辑](../app/agents/report.py)与[结果分类](../app/agents/outcome.py)分别处理可交付内容和完成边界。`partial` 仍可生成、保存并返回报告，需结合缺口和中断原因理解。取证、语义支持、交付、人工确认解决与修复执行是不同状态。

[人工修复提案](controlled-repair.md)是可选流程。默认保留只读建议、人工核查与结案。显式启用平台修复后，新报告还需通过来源与版本准入才能创建提案，operator 分别确认审批和执行。检查点不会重放修复写操作。

当前运行方式见 [Windows 站点说明](../README_LOCAL.md#常驻实例)。早期演示的预算和源码指纹见 [v2 演示记录](current-v2.md)，指标口径与限制见[评估阅读指南](evaluation-guide.md)。

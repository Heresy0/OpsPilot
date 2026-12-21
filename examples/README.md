# 配置示例与专题指南

[项目首页](../README.md) · [本地启动](../README_LOCAL.md) · [脚本导航](../scripts/README.md) · [版本运行手册](../README.md#文档导航)

## 选择配置模板

| 接入场景 | 示例与说明 |
| --- | --- |
| 首次登记服务 | [基础模板](services.example.json) · [生成与免费预检](../README_LOCAL.md#服务登记模板与免费预检) |
| 多服务及依赖关系 | [企业服务](services.enterprise.example.json) · [企业技术栈](services.enterprise-stack.example.json) |
| 手册与知识检索 | [服务配置](services.rag.example.json) · [手册数据](runbooks.example.json) · [接入指南](runbook-rag.md) |
| 维护操作 | [维护目标](services.maintenance.example.json) · [执行器说明](maintenance-executors.md) |
| 诊断资料 | [诊断包](diagnostic-packs.example.json) |

把模板复制为本机配置后再填写实际地址与身份。真实凭据和 `*.local.json` 留在本机。

## 阅读专题

| 阅读目的 | 文档 |
| --- | --- |
| 理解目录职责、四个模型角色和完整调用链 | [架构与代码导览](architecture.md) |
| 核对 LangGraph 节点、迁移对照与回滚点 | [LangGraph 迁移说明](langgraph-migration.md) |
| 核对图检查点、调用账本和中断恢复边界 | [检查点接入说明](checkpoint-recovery.md) |
| 追加证据、发起关联诊断或审批修复 | [补充信息](followup-diagnosis.md) · [受控修复](controlled-repair.md) |
| 理解哪些指标能说明什么、成绩有哪些局限 | [评估阅读指南](evaluation-guide.md) |
| 按问题、重构、收益和局限讲述项目 | [面试讲述简版](interview.md) |
| 复核早期演示、预算、源码指纹和历史验收 | [v2 诊断引擎演示](current-v2.md) |
| 通过 MCP 客户端调用六类只读工具 | [MCP 工具服务](mcp-tools.md) |

## 历史材料

`showcase/` 保存重构前及各次实验时点的说明，阅读入口为[历史实验索引](https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/archive/experiments/README.md)。其中的“当前”“最新”和成绩属于原版本，不代表当前 v2。历史正文及冻结引用保持原路径。

历史演示复核需要对应时点的本机数据库或运行档案。早期 8176 演示的只读核验见[历史整理记录](https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/archive/experiments/navigation-tidy-20261019.json)。

# 配置示例与专题指南

[项目首页](../README.md) · [本地启动](../README_LOCAL.md) · [脚本导航](../scripts/README.md) · [版本运行手册](../README.md#文档导航)

## 选择配置模板

| 接入场景 | 示例与说明 |
| --- | --- |
| 首次登记服务 | [基础模板](services.example.json) · [生成与免费预检](../README_LOCAL.md#服务登记模板与免费预检) |
| 多服务及依赖关系 | [企业服务](services.enterprise.example.json) · [企业技术栈](services.enterprise-stack.example.json) |
| 手册与知识检索 | [服务配置](services.rag.example.json) · [手册数据](runbooks.example.json) · [接入指南](runbook-rag.md) |
| 诊断资料 | [诊断包](diagnostic-packs.example.json) |

把模板复制为本机配置后再填写实际地址与身份。真实凭据和 `*.local.json` 留在本机。

## 阅读专题

| 阅读目的 | 文档 |
| --- | --- |
| 理解目录职责、四个模型角色和完整调用链 | [架构与代码导览](architecture.md) |
| 核对 LangGraph 节点、迁移对照与回滚点 | [LangGraph 迁移说明](langgraph-migration.md) |
| 核对图检查点、调用账本和中断恢复边界 | [检查点接入说明](checkpoint-recovery.md) |
| 追加证据或发起关联诊断 | [补充信息](followup-diagnosis.md) |
| 理解哪些指标能说明什么、成绩有哪些局限 | [评估阅读指南](evaluation-guide.md) |
| 按问题、重构、收益和局限讲述项目 | [面试讲述简版](interview.md) |
| 复核早期演示、预算、源码指纹和历史验收 | [v2 诊断引擎演示](current-v2.md) |
| 通过 MCP 客户端调用六类只读工具 | [MCP 工具服务](mcp-tools.md) |

## 历史材料

[历史展示材料](https://github.com/Heresy0/OpsPilot/tree/d6c69ed87a85e903f4d3da1478a3155715dfe77b/examples/showcase)和对应的旧实验输入一起归档。历史成绩只适用于各自的源码和输入，详见[评估入口](../evals/README.md#历史材料)。

历史演示复核需要对应时点的本机数据库或运行档案。早期 8176 演示的只读核验见[历史整理记录](https://github.com/Heresy0/OpsPilot/blob/5b9a7e92e01b1e2bf2f93b34b2088af041b12946/archive/experiments/navigation-tidy-20261019.json)。

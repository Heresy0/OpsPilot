# 合成输入与接口契约

| 目录 | 使用方 | 内容 |
| --- | --- | --- |
| [incident/](incident/catalog.json) | 诊断 CLI、工作台演示、工程测试 | 六个合成故障案例和目录清单。随应用打包，观测中不放参考答案 |
| [v12/](v12/) | Go 接收器、Python 回放、前端契约检查 | [契约](v12/contracts.json)、[输入](v12/inputs.json)与[预期结果](v12/expected.json) |

诊断案例按 `case_id` 与 [评估清单](../evals/incident/manifest.json) 和 [参考答案](../evals/incident/gold/) 对应。只把观测交给诊断流程。新增案例后从仓库根目录运行 `python -m evals.incident.check_fixtures`。

事件契约变更时同步检查 `tests.tools.test_v12_contracts`、Go 相关包的测试及 `node --test front/agent_front/scripts/check-v12-contracts.mjs`。大量合成告警由 [benchmarks/](../benchmarks/README.md) 按种子生成，输出留在本机 `output/`。

# 诊断评估与报告统计

[当前诊断流程](../examples/current-v2.md)使用 `autonomous_v2 / closed_loop`。先用固定响应验证流程，再按[评估阅读指南](../examples/evaluation-guide.md)区分流程完成、报告交付和根因正确。脚本响应、真实模型调用、AI 裁决分别统计，未知指标保留为 null。

## 当前可用工具

从仓库根目录运行。以下命令使用合成数据和固定响应，无需模型密钥。重复执行时请换用新的输出目录。

```powershell
.\.venv\Scripts\python.exe -m evals.incident.check_fixtures
.\.venv\Scripts\python.exe -m evals.evaluate_autonomous --scripted --cases case_001 --output output/diagnosis-check
.\.venv\Scripts\python.exe -m evals.evaluate_autonomous_closed_loop --scripted --stage e2e --cases probe_scope --repeats 1 --output output/loop-check
```

| 任务 | 入口 |
| --- | --- |
| 核对[案例输入](../fixtures/README.md)、时间线和独立参考答案 | [incident/check_fixtures.py](incident/check_fixtures.py) |
| 自主调查与固定审阅 | [evaluate_autonomous.py](evaluate_autonomous.py) |
| 挑战、返工和诊断闭环 | [evaluate_autonomous_closed_loop.py](evaluate_autonomous_closed_loop.py) · [案例定义](closed_loop_cases.py) |
| 检查两组结果能否直接比较 | [compare_autonomous_controls.py](compare_autonomous_controls.py) |
| 统计已保存的报告和角色活动 | [summarize_runs.py](summarize_runs.py) · [summarize_agent_iterations.py](summarize_agent_iterations.py) · [统计口径](run-statistics.md) |

参数和调用模式见各入口的 `--help`，真实调用需要明确预算。工程回归见 [tests/evals/](../tests/evals/)，前端交付检查见[脚本导航](../scripts/README.md#诊断与前端演示)，吞吐和延迟测试见 [benchmarks/](../benchmarks/README.md)。

## 历史材料

[results/](results/) 仅保留共享说明引用的六份原始结果。内部的路径、源码指纹和评分属于当时的版本，复核时使用对应提交。

- [冻结配对](results/frozen-version-validation-20261018.json)、[跨案例评分](results/rca-cross-case-scorecard-20261018.json)与[评测设计](results/rca-cross-case-validation-20261018.json)记录当时的质量实验。
- [图编排迁移](results/langgraph-migration-validation-20261019.json)、[检查点恢复](results/checkpoint-recovery-validation-20261019.json)和[补充诊断](results/report-followup-fix-validation-20261020.json)记录工程验证。

本机 `archive/experiments/` 按来源提交保留原相对路径和 SHA-256 清单。旧版执行代码见 [5f44d79](https://github.com/Heresy0/OpsPilot/tree/5f44d7956d5d3c012715723af4685aa13f16b4f8)，历史数据集、配套输入和展示记录见 [d6c69ed](https://github.com/Heresy0/OpsPilot/tree/d6c69ed87a85e903f4d3da1478a3155715dfe77b)。新检出可直接运行上面的免费检查，不依赖本地归档。

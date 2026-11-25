"""估算剩余阶段所需的准入额度，由 RunContext 约束实际调用。

这些辅助函数只计算额度。返工和协议纠正成为实际待办步骤后，才纳入
计算。
"""
from dataclasses import dataclass
import time


@dataclass(frozen=True)
class BudgetView:
    models: int
    tools: int
    seconds: float


@dataclass(frozen=True)
class StageQuote:
    stages: tuple[str, ...]

    @property
    def models(self):
        return len(self.stages)


def stage_quote(*, phase='initial', enable_challenge=False, correction_needed=False):
    """估算一次草稿或修订生成及其核查所需的调用次数。

    已知协议错误可能需要一次纠正。发生错误前，未使用的纠正机会
    不计入所需的准入额度。
    """
    if phase not in {'initial', 'rework'}:
        raise ValueError('unknown collection phase')
    stages = ['draft' if phase == 'initial' else 'revision', 'review']
    if enable_challenge:
        stages.append('challenge')
    if correction_needed:
        stages.append('protocol_correction')
    return StageQuote(tuple(stages))


def remaining(context):
    with context.lock:
        return BudgetView(context.limits.model_calls - context.counts['model_calls'],
                          context.limits.tool_calls - context.counts['tool_calls'],
                          context.limits.seconds - context.elapsed())


def collection_reservation(context, *, phase='initial', enable_challenge=False,
                           correction_needed=False):
    """为实际剩余阶段预留额度，低额度下保留一次初始读取机会。

    预算只有三次模型调用时，初始读取决策、草稿和审阅可以用完额度。
    质疑无法执行时，相应条目须保持未评估。返工仍须为完整复核保留
    所需调用次数，以便检查已有草稿。

    """
    models = stage_quote(phase=phase, enable_challenge=enable_challenge,
                         correction_needed=correction_needed).models
    if phase == 'initial':
        return min(models, max(0, context.limits.model_calls - 1))
    return models


def collect_stop_reason(context, *, reserve_models, new_reads=0, max_new_reads=None,
                        no_progress=0, max_no_progress=3):
    """说明取证为何停止，并区分预留额度与额度用尽。

    ``new_reads`` 统计新范围的实际读取尝试，包括完整查空和来源失败。
    它限制本阶段的工作量。观测新增与语义进展另行判断。复用或拒绝的查询
    提案单独计入连续无进展（``no_progress``）上限。

    """
    view = remaining(context)
    if view.seconds <= 0:
        return 'TIME_BUDGET_EXCEEDED'
    if view.models <= 0:
        return 'MODEL_BUDGET_EXHAUSTED'
    if max_new_reads is not None and new_reads >= max_new_reads:
        return 'COLLECTION_READ_LIMIT_REACHED'
    if no_progress >= max_no_progress:
        return 'NO_TOOL_PROGRESS'
    if view.tools <= 0:
        return 'TOOL_BUDGET_EXHAUSTED'
    if view.seconds <= context.limits.reserve_seconds:
        return 'COLLECTION_TIME_RESERVED'
    if view.models <= reserve_models:
        return 'COLLECTION_FINALIZATION_RESERVED'
    return None


def can_collect(context, *, reserve_models, new_reads=0, max_new_reads=None,
                no_progress=0, max_no_progress=3):
    return collect_stop_reason(context, reserve_models=reserve_models,
        new_reads=new_reads, max_new_reads=max_new_reads, no_progress=no_progress,
        max_no_progress=max_no_progress) is None


def can_explore(context, *, correction_available=True):
    """检查额度是否允许一次调查决策、一次最终草稿、一次审阅和可选的协议纠正。"""
    view = remaining(context)
    return (view.models >= 3 + int(correction_available) and view.tools > 0
            and view.seconds > context.limits.reserve_seconds)


def can_finalize(context):
    view = remaining(context)
    return view.models > 0 and view.seconds > 0

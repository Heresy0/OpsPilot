"""按授权范围比较查询参数，覆盖判断只依据已有查询记录。"""
from datetime import datetime
import json
from pydantic import ValidationError
from evidence.contracts import TOOL_ARGS


def covers(tool, actual, required):
    if tool not in {'get_service_metrics', 'get_service_logs', 'get_recent_changes'}:
        return actual == required
    if (datetime.fromisoformat(actual['start']) > datetime.fromisoformat(required['start'])
            or datetime.fromisoformat(actual['end']) < datetime.fromisoformat(required['end'])):
        return False
    if tool == 'get_service_metrics':
        return (set(required['metrics']) <= set(actual['metrics'])
                and actual['granularity'] == required['granularity'])
    if tool == 'get_service_logs' and actual['category'] != required['category']:
        return False
    filters = ('level', 'error_code') if tool == 'get_service_logs' else ('category',)
    return all(actual.get(key) is None or actual.get(key) == required.get(key) for key in filters)


def complete_read(row):
    """只有完整的数据源响应才能覆盖另一个查询。

    数据源错误和受限或截断的样本只记录本次尝试，窗口内未观测的部分仍然未知。
    保留完全相同的查询尝试，供调用方避免自动重试同一请求。
    """
    return row['status'] in {'ok', 'empty'} and not row.get('truncated', False)


def matching_reads(tool, args, results):
    """按账本顺序返回完全匹配的尝试或覆盖范围更大的完整查询。"""
    if tool not in TOOL_ARGS:
        return []
    try:
        # 账本参数已应用这些默认值，并使用 UTC 序列化时间。
        # 只是写法不同的同一请求仍计为一次尝试。
        args = TOOL_ARGS[tool].model_validate_json(json.dumps(args)).model_dump(mode='json')
    except (ValidationError, ValueError, TypeError):
        return []
    return [row for row in results.values() if row['tool'] == tool
            and (row['args'] == args or complete_read(row) and covers(tool, row['args'], args))]


def read_state(row):
    """描述数据采集状态，诊断结论由后续流程判断。"""
    if row['status'] == 'error':
        return ('channel_unavailable' if row.get('error') in {
            'SOURCE_NOT_CONFIGURED', 'LOG_CATEGORY_NOT_REGISTERED', 'METRIC_NOT_REGISTERED',
            'RAG_INDEX_NOT_READY', 'RAG_UNAVAILABLE', 'RAG_DATABASE_NOT_CONFIGURED'} else 'failed')
    if row.get('truncated', False):
        return 'truncated'
    return 'complete_empty' if row['status'] == 'empty' else 'complete'


def covering_empty(tool, args, results):
    """覆盖范围更大的完整查询若为空，收紧其过滤条件后也不会得到记录。

    受限、截断、失败或范围不同的查询不能用于这一判断。
    只适用于同一个执行器的授权运行和不可变查询账本。
    """
    return next((row for row in results.values() if row['tool'] == tool
        and row['status'] == 'empty' and complete_read(row)
        and covers(tool, row['args'], args)), None)

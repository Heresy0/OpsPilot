"""已冻结的事件快照在证据、模型输入和报告中的只读视图。"""
from datetime import datetime
import re


def source_time(value):
    # datetime only retains microseconds. Compare the remaining digits at
    # event and authorization boundaries as well as retaining the source text.
    fraction = re.search(r'T[0-9:]+[.](\d+)', value)
    digits = fraction.group(1) if fraction else ''
    return datetime.fromisoformat(value), int(digits.ljust(9, '0')[6:9])


def event_rows(snapshot):
    for m in snapshot['members']:
        primary = m['alert_id'] == snapshot['primary_alert_id']
        signal = '主告警' if primary else '关联告警'
        status = '仍在触发' if m['status'] == 'firing' else '监控已恢复'
        yield dict(id=m['alert_id'], service=snapshot['service'], environment=snapshot['environment'],
                   data_version=f"{snapshot['event_id']}/r{snapshot['revision']}",
                   source_type='event_member', event_id=snapshot['event_id'], event_revision=snapshot['revision'],
                   alert_id=m['alert_id'], alertname=m['alertname'], severity=m['severity'], status=m['status'],
                   starts_at=m['starts_at'], observed_at=snapshot['observed_at'],
                   timestamp=m['ends_at'] or m['starts_at'], primary=primary,
                   summary=f"{signal} {m['alertname']} · {m['severity']} · {status}")


def event_gaps(snapshot, scope):
    gaps = []
    if snapshot['omitted_count']:
        gaps.append(f"快照省略 {snapshot['omitted_count']} 条成员明细，可在故障事件中分页核查。")
    if (source_time(snapshot['first_signal_at']) < (scope.start, 0)
            or source_time(snapshot['last_signal_at']) > (scope.end, 0)):
        gaps.append('部分信号超出本轮授权时间窗，请另行核查。取证查询仍限于原工单时间窗。')
    if 0 < snapshot['active_count'] < snapshot['total_count']:
        gaps.append('成员恢复状态不一致，请核查仍在触发的信号和已恢复成员之间的差异。')
    elif snapshot['active_count'] == 0:
        gaps.append('监控已恢复，业务恢复和根因仍需人工核查。')
    if snapshot['total_count'] == 1:
        gaps.append('当前事件只有一条告警，缺少其他成员的独立印证。')
    return gaps


def model_context(snapshot):
    return {**{k: snapshot[k] for k in ('event_id', 'revision', 'observed_at', 'primary_alert_id',
        'active_count', 'total_count', 'rule_counts', 'peak_severity', 'first_signal_at', 'last_signal_at', 'omitted_count')},
        'scope_note': '事件成员只说明监控信号及其状态。分别核对支持和反证，根因需要独立观测。工具查询仅限原工单范围。'}


def report_lines(snapshot, evidence):
    lines = ['', '## 联合诊断快照', f"事件 {snapshot['event_id']}，修订 {snapshot['revision']}，"
             f"观测于 {snapshot['observed_at']}，活动 {snapshot['active_count']}/{snapshot['total_count']}。",
             '关联规则只能说明信号被分到同一事件。业务恢复和根因需独立核查。']
    for item in evidence:
        row = item['payload']
        if row.get('source_type') == 'event_member':
            lines.append(f"- {row['summary']} · 实例 {row['alert_id']} · {row['timestamp']} · {item['evidence_id']}")
    return lines

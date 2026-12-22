"""核验审阅版本，汇总证据、结论与信息缺口并渲染报告。"""
from copy import deepcopy

from agents import ENGINE_ID, ENGINE_VERSION, PROMPT_VERSION
from agents.collection import collection_view
from evidence.model_view import evidence_view


def publish(draft, reviews, executor, context, failures, stop, events, ticket, decisions, repairs):
    from agents.outcome import SCRAPE_METRICS, only_scrape_failure, only_event_signals
    from agents.review import review_matches, evidence_pack_version
    current_packs = {evidence_pack_version(executor),
                     evidence_pack_version(executor, collection=collection_view(executor))}
    if reviews.evidence_pack_version not in current_packs:
        reviews = reviews.model_copy(update={
            'items': [item.model_copy(update={'protocol_status': 'not_run', 'relation': None,
                       'issue': 'REVIEW_EVIDENCE_PACK_STALE'}) for item in reviews.items],
            'errors': [*reviews.errors, {'category': 'policy', 'code': 'REVIEW_EVIDENCE_PACK_STALE', 'path': '$'}]})
    review_items = reviews.items
    targets = {item.id: item for item in [*draft.claims, *draft.next_steps]}
    by_id = {item.target_id: item for item in review_items if item.target_id in targets
             and review_matches(item, targets[item.target_id], reviews.evidence_pack_version)}
    review_failures = []
    for error in reviews.errors:
        item = by_id.get(error.get('target_id'))
        recovered = bool(item and item.protocol_status == 'valid') or (
            reviews.attempts > 1 and bool(by_id) and all(item.protocol_status == 'valid' for item in by_id.values())
            and error.get('path') == '$')
        review_failures.append({'stage': 'review', **error, 'recovered': recovered})
    failures = [*failures, *review_failures]
    unresolved_failures = [failure for failure in failures if not failure.get('recovered')]
    hypotheses, actions, pending, gaps = [], [], [], list(draft.gaps)
    for claim in draft.claims:
        review = by_id.get(claim.id)
        relation = review.relation if review and review.protocol_status == 'valid' else None
        limited = relation == 'supported' and only_scrape_failure(claim,executor.evidence)
        signal_only = relation == 'supported' and only_event_signals(claim, executor.evidence)
        if limited or signal_only:
            relation = 'insufficient'
        explanation = ('告警关联可以作为调查线索，尚缺独立的根因证据。' if signal_only else
                       '只能确认监控采集失败，业务可用性和原因尚未核实。' if limited else
                       review.issue if review else '尚未完成审阅')
        hypotheses.append({'hypothesis_id': claim.id, 'cause': claim.statement, 'level': claim.level,
            'support_refs': [r.model_dump(mode='json') for r in claim.refs],
            'counter_refs': [r.model_dump(mode='json') for r in claim.counter_refs],
            'status': {'supported': 'supported', 'contradicted': 'refuted', 'partial': 'unresolved', 'insufficient': 'unresolved'}.get(relation, 'tentative'),
            'evidence_explanation': explanation, 'pending_checks': []})
        if relation not in {'supported', 'contradicted'}:
            gaps.append(f'{claim.id}：' + explanation)
    for action in draft.next_steps:
        review = by_id.get(action.id)
        data = {'action': action.action, 'condition': action.condition,
                'expected_result': '取得当前未知信息，依据实际结果支持、收窄或保留候选；不预设原因成立。',
                'risk': '人工只读核实，遵守现有服务范围与访问权限。', 'kind': 'manual_check',
                'requires_approval': False, 'checks': [], 'repair': None}
        if review and review.protocol_status == 'valid' and review.relation == 'supported':
            actions.append(data)
        else:
            pending.append({**data, 'target_id': action.id, 'executable': False, 'review_verdict': 'uncertain',
                            'review_reason': review.issue if review else '尚未审阅'})
    for row in executor.check_results.values():
        if row['tool'] == 'get_service_metrics' and row['truncated'] and row['status'] != 'error':
            gaps.append('指标采样不完整，正常单点不能排除故障。请缩小告警时段，分别核对异常与恢复样本。')
        elif row['status'] == 'error' or row['truncated']:
            gaps.append(f"{row['tool']}：" + ('查询失败 ' + str(row['error']) if row['status'] == 'error' else '样本截断'))
    gaps.extend(f"{f['stage']}：{f.get('code', 'INVALID_ITEM')}（{f.get('category', 'protocol')}）" for f in unresolved_failures)
    facts = [f.model_dump(mode='json') for f in draft.facts]
    from agents.outcome import classify_outcome
    outcome = classify_outcome(draft, reviews, executor, failures, stop, ticket,
                               collection=collection_view(executor))
    context.stop_reason = outcome.pop('reason')
    failed_scrapes = [e.evidence_id for e in executor.evidence.values()
                      if e.payload.get('metric') in SCRAPE_METRICS and e.payload.get('value') == 0]
    if failed_scrapes:
        gaps.append('监控抓取失败（' + ', '.join(failed_scrapes[:3]) +
                    '）。历史活跃数不能证明故障时进程仍在运行，需独立核对进程、网络与采集端。')
    event = getattr(executor.provider, 'event_snapshot', None)
    if event:
        from evidence.events import event_gaps
        gaps.extend(event_gaps(event, ticket.scope))
        if 'EVENT_SIGNALS_ONLY' in outcome['run_outcome']['investigation']['blockers']:
            gaps.append('未取得独立的服务观测，只能核对事件中的监控信号。')
    if not executor.evidence:
        gaps.append('未取得当前观测；不能确认故障机制或服务健康。')
    used_ids = {ref.evidence_id for target in [*draft.facts, *draft.claims, *draft.next_steps]
                for ref in target.refs}
    used_ids.update(ref.evidence_id for claim in draft.claims for ref in claim.counter_refs)
    used_ids.update(ref.evidence_id for review in review_items for ref in review.refs)
    result = {'run_id': context.run_id, 'engine_id': ENGINE_ID, 'workflow_version': ENGINE_VERSION,
        'prompt_version': PROMPT_VERSION, 'task_type': 'incident_collaboration', 'workflow': 'autonomous_v2',
        'purpose': ticket.purpose, **outcome,
        'data_source': executor.provider.name, 'repair_eligible': False,
        'semantic_review': {'judgment_source': 'model', 'human_verified': False,
                            'causality_verified_by_program': False},
        'output': {'findings': facts, 'hypotheses': hypotheses, 'recommended_actions': actions,
                   'missing_information': list(dict.fromkeys(gaps)), 'escalation_team': None},
        'pending_actions': pending, 'evidence': [e.model_dump(mode='json') for e in executor.evidence.values()],
        'sources': [evidence_view(e) for e in executor.evidence.values()], 'used_evidence_ids': sorted(used_ids),
        'collection': collection_view(executor), 'protocol_failures': failures,
        'item_reviews': [r.model_dump(mode='json') for r in review_items],
        'reviews': [{'revision': 1, 'review': reviews.model_dump(mode='json')}],
        'drafts': [{'revision': 1, 'draft': draft.model_dump(mode='json')}],
        'task_results': [{'role': 'investigation', 'goal': '根据实际反馈自主选择登记只读检查',
                          'status': 'completed' if outcome['run_outcome']['execution']['status'] == 'completed' else 'partial',
                          'execution_status': outcome['run_outcome']['execution']['status'],
                          'model_calls': decisions, 'tool_calls': context.counts['tool_calls']}],
        'events': list(events), 'negotiation': [], 'rework_rounds': 0, 'repairs': repairs['repairs'],
        'memory_enabled': False, 'run_summary': context.summary()}
    if event:
        result['event_snapshot'] = deepcopy(event)
    result['final'] = render_report(result)
    return result


def render_report(result):
    out = result['output']
    lines = ['# 自主取证诊断报告', '', f"运行：{result['run_id']}；状态：{result['status']}；审阅：{result['review_status']}",
             '只读调查；工单尚未解决，源记录与推断分开展示。',
             '语义关系由模型判断，尚未人工复核；程序验证引用与流程边界，不证明因果。', '', '## 源记录']
    for fact in out['findings']:
        lines.append('- ' + fact['statement'])
        lines.extend(f"  - {r['evidence_id']} / {r['field_path']}" for r in fact['refs'])
    lines.extend(['', '## 机制命题与审阅'])
    lines.extend(f"- {h['hypothesis_id']} [{h['status']}] {h['cause']}；{h['evidence_explanation']}" for h in out['hypotheses'])
    if result.get('event_snapshot'):
        from evidence.events import report_lines
        lines.extend(report_lines(result['event_snapshot'], result['evidence']))
        for claim in out['hypotheses']:
            if claim['counter_refs']:
                refs = '、'.join(r['evidence_id'] for r in claim['counter_refs'])
                lines.append(f"- {claim['hypothesis_id']} 的反证引用为 {refs}")
    lines.extend(['', '## 下一步'])
    lines.extend('- ' + a['action'] + '；条件：' + a['condition'] for a in out['recommended_actions'])
    lines.extend('- [待确认] ' + a['action'] + '；' + a['review_reason'] for a in result['pending_actions'])
    lines.extend(['', '## 信息缺口', *['- ' + gap for gap in out['missing_information']]])
    summary = result['run_summary']
    lines.extend(['', f"模型 {summary['model_calls']} 次；工具尝试 {summary['tool_calls']} 次；停止：{summary['termination_reason']}。"])
    if result.get('execution_variant') == 'closed_loop':
        lines.extend(['', f"审阅返工：{result.get('rework_rounds', 0)} 轮（最多一轮，使用原总预算）。"])
        for audit in result.get('reworks', []):
            lines.append(f"- {audit.get('reason', 'UNKNOWN')}；查询台账 {audit.get('queries_before', 0)} → {audit.get('queries_after', 0)}。")
            for change in audit.get('revision_audit', []):
                lines.append(f"- {change['target_id']}：{change['operation']}；修改后重新审阅，旧批准不继承。")
        lines.append('独立范围质疑同样是模型判断；补查、收窄或撤回均不代表已查明唯一根因。')
    if result.get('followup'):
        from incidents.followups import report_lines
        lines.extend(report_lines(result['followup'], result['review_status'], result.get('source_basis')))
    return '\n'.join(lines) + '\n'

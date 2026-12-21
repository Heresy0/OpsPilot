"""分别记录执行、条目审阅和有界调查的结果。

机制判断须有相应类型的命题和当前模型审阅支持。程序依据这两类结构化
结果做分类。取证停止码描述阶段退出原因，报告未完成的原因还要结合
执行错误、来源限制和审阅状态判断。

"""
from collections import Counter

from workflow.v2.review import evidence_pack_version, review_matches


_HARD_STOPS = {
    'AUTH_ERROR', 'QUOTA_EXCEEDED', 'PROVIDER_AUTH_MISSING', 'BUDGET_EXCEEDED',
    'SCOPE_DENIED', 'TOOL_DENIED', 'WINDOW_DENIED', 'TIME_BUDGET_EXCEEDED',
    'TIMEOUT', 'MODEL_OUTPUT_INVALID', 'OUTPUT_TRUNCATED', 'CANCELLED',
}


def _error_code(error):
    if isinstance(error, str):
        return error
    if isinstance(error, dict):
        return error.get('code')
    return getattr(error, 'code', None)


# These registered metrics are derived from Prometheus up, including SOPilot's service aliases.
SCRAPE_METRICS = frozenset({'worker_up', 'scrape_up', 'index_worker_up', 'vector_worker_up',
                            'api_up', 'alertmanager_up', 'alert_gateway_up'})


def only_event_signals(claim, evidence):
    if claim.level != 'mechanism':
        return False
    sources = [evidence[r.evidence_id] for r in claim.refs if r.evidence_id in evidence]
    return (any(e.payload.get('source_type') == 'event_member' for e in sources)
            and not any(e.kind == 'observation' and e.payload.get('source_type') not in {'event_member', 'user_submission'}
                        and e.locator.split('/')[0] in {'get_service_metrics', 'get_service_logs', 'get_recent_changes'}
                        for e in sources))


def only_scrape_failure(claim, evidence):
    """Repeated failed scrapes are one signal, not independent mechanism evidence."""
    if claim.level != 'mechanism' or not claim.refs:
        return False
    payloads = [evidence[r.evidence_id].payload for r in claim.refs if r.evidence_id in evidence]
    return (len(payloads) == len(claim.refs)
            and any(p.get('metric') in SCRAPE_METRICS and p.get('value') == 0 for p in payloads)
            and all(p.get('metric') in SCRAPE_METRICS or p.get('metric') == 'workers_active'
                    or p.get('source_type') == 'event_member' for p in payloads))


def classify_outcome(draft, reviews, executor, failures, collection_stop, ticket, *, collection=None):
    """返回兼容的结果字段，并附加 ``run_outcome``。

    ``failures`` 应包含发布阶段归一化后的执行和审阅错误，以及恢复标记。
    处理过程只读取对象、预算和审阅结果。人工核查建议可以为空，机制判断
    仍需有审阅支持的类型化命题。即使报告可以交付，也明确保留已知的信息缺口。


    """
    targets = {target.id: target for target in [*draft.claims, *draft.next_steps]}
    packs = {evidence_pack_version(executor)}
    if collection is not None:
        packs.add(evidence_pack_version(executor, collection=collection))
    counts = Counter(item.target_id for item in reviews.items)
    current = {item.target_id: item for item in reviews.items
               if item.target_id in targets and counts[item.target_id] == 1
               and reviews.evidence_pack_version in packs
               and review_matches(item, targets[item.target_id], reviews.evidence_pack_version)}
    valid = {key: item for key, item in current.items() if item.protocol_status == 'valid'}
    accepted_claims = {claim.id for claim in draft.claims if claim.id in valid
                       and not (valid[claim.id].relation == 'supported' and (only_scrape_failure(claim, executor.evidence)
                                or only_event_signals(claim, executor.evidence)))
                       and valid[claim.id].relation in {'supported', 'contradicted'}}
    accepted_checks = {check.id for check in draft.next_steps if check.id in valid
                       and valid[check.id].relation == 'supported'
                       and valid[check.id].submitted_decision in {None, 'appropriate'}}
    assessed_ids = accepted_claims | accepted_checks
    all_reviewed = bool(targets) and set(targets) == assessed_ids
    review_status = ('passed' if all_reviewed else 'needs_information' if valid else 'not_performed')
    mechanisms = [claim.id for claim in draft.claims if claim.level == 'mechanism'
                  and claim.id in accepted_claims and valid[claim.id].relation == 'supported']
    unresolved = [error for error in failures if not error.get('recovered')]
    failure_codes = list(dict.fromkeys(str(error.get('code', 'INVALID_ITEM')) for error in unresolved))
    # 即使调用方未重复记录同一个错误，也保留真正的取证中断。
    # 正常的取证停止或收尾预算预留属于阶段边界，
    # 终态原因还要结合实际执行和审阅结果。
    if collection_stop in _HARD_STOPS and collection_stop not in failure_codes:
        failure_codes.append(collection_stop)
    source_limits = []
    for row in executor.check_results.values():
        if row.get('status') == 'error' or row.get('truncated'):
            source_limits.append({'tool': row['tool'], 'status': row['status'],
                                  'truncated': bool(row.get('truncated')),
                                  'error_code': _error_code(row.get('error'))})
    facts_available = bool(draft.facts)
    observations = [item for item in executor.evidence.values() if item.kind == 'observation']
    user_count = sum(item.payload.get('source_type') == 'user_submission' for item in observations)
    independent_count = sum(item.payload.get('source_type') != 'user_submission'
        and item.locator.split('/')[0] in {'get_service_metrics', 'get_service_logs', 'get_recent_changes'}
        for item in observations)
    event_only = independent_count == 0 and any(item.payload.get('source_type') == 'event_member' for item in observations)
    user_only = bool(user_count) and independent_count == 0
    status_check = ticket.purpose == 'status_check'
    blockers = []
    if failure_codes:
        blockers.append('EXECUTION_FAILURE')
    if source_limits:
        blockers.append('SOURCE_LIMITED')
    if not facts_available:
        blockers.append('NO_CURRENT_OBSERVATIONS')
    if event_only:
        blockers.append('EVENT_SIGNALS_ONLY')
    if user_only:
        blockers.append('USER_SOURCES_UNVERIFIED')
    if not status_check:
        if not all_reviewed:
            blockers.append('REVIEW_INCOMPLETE')
        if not mechanisms:
            blockers.append('NO_SUPPORTED_MECHANISM')
    completed = not blockers
    if failure_codes:
        reason = failure_codes[0]
    elif source_limits:
        reason = 'SOURCE_UNAVAILABLE' if any(row['status'] == 'error' for row in source_limits) else 'SOURCE_TRUNCATED'
    elif not facts_available:
        reason = 'NO_CURRENT_OBSERVATIONS'
    elif event_only:
        reason = 'EVENT_SIGNALS_ONLY'
    elif user_only:
        reason = 'USER_SOURCES_UNVERIFIED'
    elif not status_check and not all_reviewed:
        reason = 'REVIEW_NEEDS_INFORMATION' if valid else 'REVIEW_NOT_PERFORMED'
    elif not status_check and not mechanisms:
        reason = 'NO_SUPPORTED_MECHANISM'
    else:
        reason = 'STATUS_CHECK_COMPLETED' if status_check else 'FINISHED'
    if completed:
        investigation_status = 'limited' if draft.gaps else 'status_checked' if status_check else 'bounded_diagnosis'
    elif source_limits or failure_codes:
        investigation_status = 'handoff'
    elif mechanisms:
        investigation_status = 'limited'
    else:
        investigation_status = 'unresolved'
    basis = ('observed_status' if status_check else 'model_reviewed_bounded_mechanism') if completed else None
    result = {
        'status': 'completed' if completed else 'partial',
        'business_result': ('status_checked' if status_check else 'diagnosis_available') if completed else 'needs_information',
        'review_status': review_status,
        'reason': reason,
        'diagnosis_readiness': {
            'report_status': 'reviewed_with_limitations' if completed and draft.gaps else 'reviewed' if completed else 'incomplete',
            'meaning': '完成仅表示受限报告可交付；模型审阅不证明唯一根因、服务全面正常、问题已解决或具备修复资格。',
        },
        'run_outcome': {
            'execution': {'status': 'interrupted' if failure_codes else 'completed',
                          'collection_stop': collection_stop, 'failure_codes': failure_codes},
            'review': {'status': review_status, 'target_count': len(targets),
                       'valid_target_count': len(valid),
                       'unresolved_target_ids': sorted(set(targets) - assessed_ids)},
            'investigation': {'status': investigation_status,
                              'supported_mechanism_ids': mechanisms,
                              'known_unknowns': list(draft.gaps),
                              'source_limitations': source_limits, 'blockers': blockers},
            'completion_basis': basis,
            'human_verified': False,
            'causality_verified_by_program': False,
        },
    }
    if user_count:
        result['source_basis'] = {'status': 'user_only' if user_only else 'mixed_sources',
            'user_observations': user_count, 'independent_observations': independent_count,
            'user_sources_independently_verified': False}
        if user_only:
            result['diagnosis_readiness'].update(report_status='user_material_only',
                meaning='报告可交付，但仅基于未经独立核验的用户材料，不代表已取得独立当前观测或确认根因。')
    return result

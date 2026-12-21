"""从两条固定契约样本构造有回执、一个成员仍活动的隔离快照。"""
import json
from pathlib import Path
from uuid import uuid4


def event_sample(actor, document, *, recovered=False, mixed=False, total=2):
    data = json.loads((Path(__file__).resolve().parents[1] / 'fixtures/v12/contracts.json').read_text(encoding='utf-8'))
    detail = data['detail']
    eid, iid = str(uuid4()), str(uuid4())
    detail['policy_snapshot']['rules'] = ['Down', 'Other']
    first, second = data['members']['items']
    members = [dict(first, event_id=eid, severity='high', alertname='Down')]
    for idx in range(1, min(20, total)):
        row = dict(second, alert_id=second['alert_id'] if idx == 1 else str(uuid4()), event_id=eid, severity='high',
                   alertname='Other' if mixed and idx == 1 else 'Down')
        if not recovered:
            row.update(status='firing', ends_at=None)
        members.append(row)
    if not recovered:
        detail.update(status='firing', sealed_at=None, seal_reason=None, resolved_at=None)
    rules = [dict(rule='Down', total_count=total-int(mixed), severities=['high'],
                  active_count=0 if recovered else total-1-int(mixed))]
    if mixed:
        rules.append(dict(rule='Other', total_count=1, active_count=0 if recovered else 1, severities=['high']))
    detail.update(event_id=eid, revision=total+3, job_id=iid, incident_id=iid, source='test', severity='high',
                  peak_severity='high', tenant_id=actor.tenant_id, owner_id=actor.user_id, total_count=total,
                  active_count=0 if recovered else total-1, service=document['service'], environment=document['environment'],
                  service_version=document['service_version'], first_signal_at=first['starts_at'],
                  last_signal_at=second['ends_at'] if recovered else first['ends_at'], members=members, rule_counts=rules,
                  omitted_count=total-len(members))
    return detail


def deliver(service, actor, document, sample):
    route = dict(tenant_id=actor.tenant_id, owner=actor.user_id, source=sample['source'], service=sample['service'],
                 environment=sample['environment'], version=sample['service_version'], rules=['Down', 'Other'])
    service.bridge_routes = (('TEST_BRIDGE', route),)
    ref = {k: sample[k] for k in ('event_id', 'event_revision', 'ticket_reason')}
    return service.put_alert_incident(sample['incident_id'], dict(document, reported_severity='high', demo_case_id=None),
                                      'a'*64, actor, 'Down', ref)

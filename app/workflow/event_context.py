"""为关联工单冻结一次授权范围内的观测。检查点恢复不再读取接收器。"""
from collections import Counter

from pydantic import Field, model_validator

from evidence.events import source_time
from incidents.support import IncidentError
from providers.events import (Count, EventDetail, EventModel, Member, Name, Positive, Severity,
                              SourceTime, control_event, linked_source, verify_receipt)
from providers.errors import ProviderError


class RuleCount(EventModel):
    rule: Name
    active_count: Count
    total_count: Positive
    severities: list[Severity] = Field(min_length=1, max_length=5)


class EventSnapshot(EventDetail):
    tenant_id: Name
    owner_id: Name
    source: Name
    first_signal_at: SourceTime
    last_signal_at: SourceTime
    rule_counts: list[RuleCount] = Field(min_length=1, max_length=64)
    members: list[Member] = Field(min_length=1, max_length=20)
    omitted_count: Count

    @model_validator(mode='after')
    def validate_members(self):
        rules = {r.rule: r for r in self.rule_counts}
        levels = {level for group in rules.values() for level in group.severities}
        if (self.peak_severity not in levels or self.severity not in levels
                or len(rules) != len(self.rule_counts) or not set(rules).issubset(self.policy_snapshot.rules)
                or self.total_count != sum(r.total_count for r in rules.values())
                or self.active_count != sum(r.active_count for r in rules.values())
                or len(self.members) != min(20, self.total_count)
                or self.omitted_count != self.total_count - len(self.members)
                or self.members[0].alert_id != self.primary_alert_id
                or len({m.alert_id for m in self.members}) != len(self.members)):
            raise ValueError('inconsistent event aggregates')
        counts = Counter()
        first, last = source_time(self.first_signal_at), source_time(self.last_signal_at)
        for m in self.members:
            if (m.event_id != self.event_id or m.alertname not in rules
                    or m.severity not in rules[m.alertname].severities
                    or (m.alert_id == self.primary_alert_id) != (m.join_reason == 'first_firing')
                    or not first <= source_time(m.starts_at) <= source_time(m.ends_at or m.starts_at) <= last):
                raise ValueError('invalid event member')
            counts[m.alertname, m.status] += 1
        for rule, r in rules.items():
            if (r.active_count < counts[rule, 'firing']
                    or r.total_count - r.active_count < counts[rule, 'resolved']
                    or len(set(r.severities)) != len(r.severities)):
                raise ValueError('invalid event rule counts')
        return self


def verify_automatic(snapshot, job, policy):
    if not policy or not policy.allow_events or policy.model_dump(mode='json') != job['policy']:
        raise IncidentError('AUTHORIZATION_CHANGED')
    if not snapshot.active_count:
        raise IncidentError('EVENT_RECOVERED')
    if (len(snapshot.rule_counts) != 1 or snapshot.rule_counts[0].rule != job['rule']
            or job['rule'] != policy.rule or not set(snapshot.rule_counts[0].severities).issubset(policy.severities)):
        raise IncidentError('EVENT_NOT_AUTHORIZED')


def freeze_event(workflow, principal, incident, claim):
    link = workflow._store.event_link(incident['id'], principal)
    if (not link or incident.get('demo_case_id') or principal.role != 'operator'
            or any(link[k] != incident.get(k) for k in
                   ('service', 'environment', 'service_version', 'event_id', 'event_revision', 'ticket_reason'))):
        raise IncidentError('EVENT_SCOPE_DENIED', 403)
    endpoint, route = linked_source(workflow, principal, link)
    if route['version'] != link['service_version']:
        raise IncidentError('SERVICE_DISABLED_OR_CHANGED')
    eid = link['event_id']
    try:
        snapshot = control_event(endpoint, route, f'/{eid}/snapshot', EventSnapshot, event_id=eid,
                                 filters={'incident_id': incident['id']})
        verify_receipt(snapshot, link)
    except IncidentError as exc:
        if exc.code in {'EVENT_REVISION_CONFLICT', 'DELIVERY_NOT_CONFIRMED', 'EVENT_UPSTREAM_UNAVAILABLE'}:
            code = 'DELIVERY_NOT_CONFIRMED' if exc.status == 409 else exc.code
            if claim:
                raise ProviderError(code, True) from None
            raise IncidentError(code, exc.status) from None
        raise
    if ((snapshot.tenant_id, snapshot.owner_id, snapshot.source) != (principal.tenant_id, principal.user_id, link['source'])
            or not {r.rule for r in snapshot.rule_counts}.issubset(route['rules'])):
        raise IncidentError('EVENT_SCOPE_DENIED', 403)
    if claim and claim.get('rule'):
        policy = workflow.queue.policies.get((principal.tenant_id, principal.user_id,
                                               incident['service'], incident['environment'], claim['rule']))
        verify_automatic(snapshot, claim, policy)
    # Membership and observations are copied once. Do not expose routing identity
    # or opaque alert fingerprints to the diagnostic model.
    return snapshot.model_dump(mode='json', exclude={'tenant_id': True, 'owner_id': True,
        'members': {'__all__': {'fingerprint'}}})

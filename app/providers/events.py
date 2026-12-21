"""仅使用服务登记中的接收器地址和凭据，限制事件响应的字段与范围。"""
from datetime import timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from incidents.support import IncidentError
from providers.errors import ProviderError
from providers.http_client import request_json

Severity = Literal['low', 'medium', 'unknown', 'high', 'critical']
Mode = Literal['immediate', 'threshold', 'record_only']
TicketReason = Literal['critical', 'high', 'unknown', 'immediate', 'threshold', 'expiry', 'manual']
Name = Annotated[str, Field(pattern=r'^[A-Za-z0-9_-]{1,80}$')]
Positive = Annotated[int, Field(strict=True, ge=1)]
Count = Annotated[int, Field(strict=True, ge=0)]
_TIME = TypeAdapter(AwareDatetime)


def _timestamp(value: str):
    # 保留控制库中用于区分实例的亚微秒余数。
    if 'T' not in value:
        raise ValueError('invalid timestamp')
    _TIME.validate_python(value)
    return value


SourceTime = Annotated[str, Field(min_length=20, max_length=35), AfterValidator(_timestamp)]


class EventModel(BaseModel):
    model_config = ConfigDict(extra='forbid')


class PolicySnapshot(EventModel):
    policy: Name
    revision: Positive
    rules: list[Name] = Field(min_length=1, max_length=64)
    window_seconds: int = Field(strict=True, ge=30, le=900)
    ticket_mode: Mode
    min_active_instances: int | None = Field(default=None, strict=True, ge=2, le=100)
    on_expiry: Literal['ticket_if_active'] | None = None

    @model_validator(mode='after')
    def check_policy(self):
        if len(set(self.rules)) != len(self.rules):
            raise ValueError('duplicate rule')
        for option in (self.min_active_instances, self.on_expiry):
            if (option is not None) != (self.ticket_mode == 'threshold'):
                raise ValueError('invalid threshold')
        return self


class EventSummary(EventModel):
    event_id: UUID
    service: Name
    environment: Literal['staging', 'production']
    service_version: str = Field(min_length=1, max_length=40)
    policy: Name
    policy_revision: Positive
    revision: Positive
    status: Literal['firing', 'resolved']
    severity: Severity
    peak_severity: Severity
    active_count: Count
    total_count: Positive
    opened_at: AwareDatetime
    accept_until: AwareDatetime
    sealed_at: AwareDatetime | None
    seal_reason: str | None = Field(max_length=240)
    resolved_at: AwareDatetime | None
    updated_at: AwareDatetime
    dispatch: Literal['none', 'pending', 'running', 'completed', 'failed']
    job_id: UUID | None
    incident_id: UUID | None
    business_status: Literal['open', 'investigating', 'awaiting_confirmation', 'resolved'] | None
    ticket_reason: TicketReason | None
    last_error: str | None = Field(default=None, pattern=r'^BRIDGE_[A-Z_]{1,64}$')

    @model_validator(mode='after')
    def check_state(self):
        resolved = self.status == 'resolved'
        if (resolved != (self.active_count == 0) or resolved != (self.resolved_at is not None)
                or self.active_count > self.total_count or self.accept_until <= self.opened_at
                or (self.sealed_at is None) != (self.seal_reason is None) or resolved and self.sealed_at is None):
            raise ValueError('inconsistent event state')
        if ((self.dispatch == 'none') != (self.job_id is None)
                or (self.job_id is None) != (self.ticket_reason is None)
                or (self.dispatch == 'completed') != (self.incident_id is not None)
                or self.incident_id and self.incident_id != self.job_id
                or self.business_status and not self.incident_id):
            raise ValueError('inconsistent event receipt')
        return self


class EventDetail(EventSummary):
    observed_at: AwareDatetime
    policy_snapshot: PolicySnapshot
    primary_alert_id: UUID
    trigger_alert_id: UUID | None
    event_revision: Positive | None

    @model_validator(mode='after')
    def check_policy(self):
        if (self.policy_snapshot.policy != self.policy or self.policy_snapshot.revision != self.policy_revision
                or self.accept_until - self.opened_at != timedelta(seconds=self.policy_snapshot.window_seconds)
                or (self.trigger_alert_id is None) != (self.job_id is None)
                or (self.event_revision is None) != (self.job_id is None)
                or self.event_revision and self.event_revision > self.revision):
            raise ValueError('inconsistent event detail')
        return self


class Member(EventModel):
    alert_id: UUID
    event_id: UUID
    alertname: Name
    fingerprint: Name
    starts_at: SourceTime
    severity: Severity
    status: Literal['firing', 'resolved']
    ends_at: SourceTime | None
    joined_at: AwareDatetime
    join_reason: Literal['first_firing', 'policy_match']

    @model_validator(mode='after')
    def check_recovery(self):
        if (self.ends_at is not None) != (self.status == 'resolved'):
            raise ValueError('inconsistent member recovery')
        return self


class Entry(EventModel):
    seq: Positive
    event_id: UUID
    revision: Positive
    action: Literal['member_added', 'member_resolved', 'member_excluded', 'severity_changed', 'ticket_requested',
                    'ticket_delivered', 'ticket_failed', 'ticket_retried', 'sealed', 'misgrouped']
    alert_id: UUID | None
    job_id: UUID | None
    actor: Name | None
    reason: str = Field(min_length=1, max_length=240)
    occurred_at: SourceTime
    received_at: AwareDatetime


class EventPage(EventModel):
    items: list[EventSummary] = Field(max_length=20)
    next: UUID | None


class MemberPage(EventModel):
    items: list[Member] = Field(max_length=20)
    next: UUID | None


class Timeline(EventModel):
    items: list[Entry] = Field(max_length=20)
    next: Positive | None


class EventResult(EventModel):
    event_id: UUID
    revision: Positive
    job_id: UUID | None
    created: bool = Field(strict=True)
    replayed: bool = Field(strict=True)


ERRORS = {403: 'EVENT_SCOPE_DENIED', 404: 'EVENT_NOT_FOUND', 409: 'EVENT_REVISION_CONFLICT',
          422: 'EVENT_REQUEST_INVALID'}


def control_event(endpoint, route, suffix, model, *, event_id=None, filters=None, body=None):
    write = body is not None
    credential = endpoint.get('retry_env' if write else 'authorization_env')
    if not credential:
        raise IncidentError('EVENT_SCOPE_DENIED', 403)
    params = {k: route[k] for k in ('source', 'service', 'environment')}
    try:
        raw = request_json(endpoint['url'], 'POST' if write else 'GET', '/internal/v1/events' + suffix,
                           params={**params, **(filters or {})}, bearer_env=credential, json_body=body,
                           error_codes=ERRORS)
        result = model.model_validate(raw)
    except ProviderError as exc:
        status = next((status for status, code in ERRORS.items() if code == exc.code), None)
        if status:
            raise IncidentError(exc.code, status) from None
        raise IncidentError('EVENT_UPSTREAM_UNAVAILABLE', 503) from None
    except ValidationError:
        raise IncidentError('EVENT_RESPONSE_INVALID', 502) from None
    rows = result.items if isinstance(result, (EventPage, MemberPage, Timeline)) else [result]
    for row in rows:
        if event_id and str(row.event_id) != str(event_id):
            raise IncidentError('EVENT_RESPONSE_INVALID', 502)
        if isinstance(row, EventSummary) and (row.service, row.environment) != (route['service'], route['environment']):
            raise IncidentError('EVENT_RESPONSE_INVALID', 502)
    return result


def linked_source(workflow, principal, link):
    endpoint = workflow.services.alert_endpoint(link['service'], link['environment'], principal)
    route = next((r for _, r in workflow.bridge_routes
                  if (r['tenant_id'], r['owner'], r['source'], r['service'], r['environment']) ==
                  (principal.tenant_id, principal.user_id, link['source'], link['service'], link['environment'])), None)
    if not route or not endpoint or endpoint['source'] != link['source']:
        raise IncidentError('EVENT_SCOPE_DENIED', 403)
    return endpoint, route


def verify_receipt(detail, link):
    if (str(detail.event_id) != link['event_id'] or str(detail.job_id) != link['incident_id']
            or detail.event_revision != link['event_revision'] or detail.ticket_reason != link['ticket_reason']
            or detail.service_version != link['service_version']):
        raise IncidentError('EVENT_LINK_MISMATCH')
    if str(detail.incident_id) != link['incident_id']:
        raise IncidentError('DELIVERY_NOT_CONFIRMED')


def seal_for_resolution(workflow, principal, link, key):
    endpoint, route = linked_source(workflow, principal, link)
    eid = link['event_id']
    detail = control_event(endpoint, route, f'/{eid}', EventDetail, event_id=eid)
    verify_receipt(detail, link)
    if not detail.sealed_at:
        body = dict(actor=principal.user_id, reason='工单结案前停止聚合', request_key=key,
                    expected_revision=detail.revision)
        result = control_event(endpoint, route, f'/{eid}/seal', EventResult, event_id=eid, body=body)
        if str(result.job_id) != link['incident_id'] or result.revision != detail.revision + 1:
            raise IncidentError('EVENT_RESPONSE_INVALID', 502)

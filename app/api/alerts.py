"""Operator-only access to the registered Go alert receiver."""
from datetime import timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator

from api.auth import Principal, get_current_principal
from providers.events import Count, Mode, TicketReason
from providers.errors import ProviderError
from providers.http_client import request_json
from workflow.dependencies import WorkflowService, get_workflow_service


router = APIRouter(prefix='/api/v1', tags=['alerts'])
AlertStatus = Literal['firing', 'resolved']
DispatchStatus = Literal['none', 'pending', 'running', 'completed', 'failed']


class AlertRecord(BaseModel):
    id: UUID
    name: str = Field(pattern=r'^[A-Za-z0-9_-]{1,120}$')
    fingerprint: str = Field(pattern=r'^[A-Za-z0-9_-]{1,128}$')
    version: str = Field(min_length=1, max_length=40)
    severity: Literal['critical', 'high', 'medium', 'low', 'unknown']
    status: AlertStatus
    starts_at: AwareDatetime
    ends_at: AwareDatetime | None
    received_at: AwareDatetime
    dispatch: DispatchStatus
    attempts: int = Field(strict=True, ge=0)
    last_error: str | None = Field(pattern=r'^BRIDGE_[A-Z_]{1,64}$')
    incident_id: UUID | None
    event_id: UUID | None = None
    ticket_reason: TicketReason | None = None
    ticket_mode: Mode | None = None
    active_count: Count | None = None
    min_active_instances: int | None = Field(default=None, strict=True, ge=2, le=100)

    @model_validator(mode='after')
    def validate_links(self):
        if ((self.event_id is None) != (self.ticket_mode is None)
                or (self.event_id is None) != (self.active_count is None)
                or (self.ticket_mode == 'threshold') != (self.min_active_instances is not None)
                or bool(self.ticket_reason) != (bool(self.event_id) and self.dispatch != 'none')):
            raise ValueError('Inconsistent event link')
        if (self.dispatch == 'completed') != (self.incident_id is not None):
            raise ValueError('Inconsistent dispatch receipt')
        if (self.status == 'resolved') != (self.ends_at is not None):
            raise ValueError('Inconsistent alert recovery')
        return self


class AlertPage(BaseModel):
    items: list[AlertRecord] = Field(max_length=20)
    next: UUID | None


class Totals(BaseModel):
    model_config = ConfigDict(extra='forbid')
    firing: int = Field(strict=True, ge=0)
    resolved: int = Field(strict=True, ge=0)
    new_jobs: int = Field(strict=True, ge=0)
    new_instances: int = Field(default=0, strict=True, ge=0)
    new_members: int = Field(default=0, strict=True, ge=0)
    new_events: int = Field(default=0, strict=True, ge=0)

    @model_validator(mode='after')
    def validate_jobs(self):
        if (self.new_jobs > self.firing or self.new_instances > self.firing + self.resolved
                or self.new_events > self.new_members or self.new_members > min(self.firing, self.new_instances)):
            raise ValueError('Inconsistent dispatch count')
        return self


class RuleCounts(Totals):
    rule: str = Field(pattern=r'^[A-Za-z0-9_-]{1,80}$')


class HotspotSummary(BaseModel):
    model_config = ConfigDict(extra='forbid')
    service: str
    environment: Literal['production', 'staging']
    source: str
    version: str = Field(min_length=1, max_length=40)
    mode: Literal['off', 'observe', 'enforce']
    quality: Literal['complete', 'warming', 'incomplete', 'degraded', 'disabled']
    state: Literal['NORMAL', 'WARNING', 'STORM', 'UNKNOWN']
    quota: Literal['normal', 'storm', 'local', 'off']
    backlog: int = Field(strict=True, ge=0)
    window_start: AwareDatetime
    window_end: AwareDatetime
    sampled_at: AwareDatetime
    total: Totals
    rules: list[RuleCounts] = Field(max_length=64)

    @model_validator(mode='after')
    def validate_window(self):
        if (self.window_end - self.window_start != timedelta(seconds=60)
                or self.window_end.timestamp() % 5 or self.sampled_at < self.window_end):
            raise ValueError('Invalid time window')
        if (len({r.rule for r in self.rules}) != len(self.rules)
                or any(sum(getattr(r, key) for r in self.rules) != getattr(self.total, key)
                       for key in ('firing', 'new_jobs', 'resolved', 'new_instances', 'new_members', 'new_events'))):
            raise ValueError('Invalid rule totals')
        if ((self.quality == 'complete') != (self.state != 'UNKNOWN')
                or (self.quality == 'disabled') != (self.mode == 'off')
                or (self.quota == 'off') != (self.mode == 'off')
                or (self.quota == 'local') != (self.mode != 'off' and self.state == 'UNKNOWN')
                or (self.quota == 'storm' and self.state != 'STORM')):
            raise ValueError('Inconsistent sampling quality')
        return self


def _source(workflow, principal, service, environment):
    if principal.role != 'operator':
        raise HTTPException(403, '仅运维人员可查看告警。')
    endpoint = workflow.services.alert_endpoint(service, environment, principal)
    if not endpoint:
        raise HTTPException(404, '当前身份没有该服务的告警来源。')
    route = next((r for _, r in getattr(workflow, 'bridge_routes', ())
                  if (r['tenant_id'], r['owner'], r['service'], r['environment'], r['source']) ==
                  (principal.tenant_id, principal.user_id, service, environment, endpoint['source'])), None)
    return endpoint, route


@router.get('/alert-hotspots', response_model_exclude_unset=True)
def alert_hotspots(request: Request, response: Response, service: str = Query(min_length=1, max_length=80),
                   environment: Literal['production', 'staging'] = Query(),
                   principal: Principal = Depends(get_current_principal),
                   workflow: WorkflowService = Depends(get_workflow_service)) -> HotspotSummary:
    response.headers['Cache-Control'] = 'no-store'
    if len(request.query_params.multi_items()) != 2:
        raise HTTPException(422, '仅接受服务和环境参数。')
    endpoint, route = _source(workflow, principal, service, environment)
    params = {'source': endpoint['source'], 'service': service, 'environment': environment}
    try:
        data = request_json(endpoint['url'], 'GET', '/internal/v1/alert-hotspots',
                            params=params, bearer_env=endpoint['authorization_env'])
        snapshot = HotspotSummary.model_validate(data)
    except ProviderError:
        raise HTTPException(503, '热点统计暂不可用，请稍后重试。') from None
    except ValidationError:
        raise HTTPException(502, '热点统计格式异常。') from None
    if (any(getattr(snapshot, k) != v for k, v in params.items())
            or (snapshot.mode != 'off' and (route is None or snapshot.version != route['version']))
            or any(not route or row.rule not in route['rules'] for row in snapshot.rules)):
        raise HTTPException(502, '热点统计范围与服务登记不一致。')
    return snapshot


@router.get('/alerts', response_model_exclude_unset=True)
def list_alerts(response: Response, service: str = Query(min_length=1, max_length=80),
                environment: Literal['production', 'staging'] = Query(),
                status: AlertStatus | None = None, dispatch: DispatchStatus | None = None,
                after: UUID | None = None, rule: str | None = Query(None, pattern=r'^[A-Za-z0-9_-]{1,80}$'),
                principal: Principal = Depends(get_current_principal),
                workflow: WorkflowService = Depends(get_workflow_service)) -> AlertPage:
    response.headers['Cache-Control'] = 'no-store'
    endpoint, route = _source(workflow, principal, service, environment)

    params = {'source': endpoint['source'], 'service': service, 'environment': environment}
    if rule:
        if not route or rule not in route['rules']:
            raise HTTPException(403, '该告警规则未在当前来源登记。')
        params['rule'] = rule
    if status:
        params['status'] = status
    if dispatch:
        params['dispatch'] = dispatch
    if after:
        params['after'] = str(after)
    try:
        data = request_json(endpoint['url'], 'GET', '/internal/v1/alerts',
                            params=params, bearer_env=endpoint['authorization_env'])
        page = AlertPage.model_validate(data)
        if rule and any(row.name != rule for row in page.items):
            raise HTTPException(502, '告警规则与筛选条件不一致。')
        return page
    except ProviderError:
        raise HTTPException(503, '告警来源暂不可用，请检查接收服务和读取凭据。') from None
    except ValidationError:
        raise HTTPException(502, '告警来源返回的数据格式异常。') from None


@router.post('/alerts/{alert_id}/retry', status_code=202)
def retry_alert(alert_id: UUID, service: str, environment: Literal['production', 'staging'],
                reason: str = Body(embed=True, min_length=1, max_length=240),
                principal: Principal = Depends(get_current_principal),
                workflow: WorkflowService = Depends(get_workflow_service)):
    endpoint = workflow.services.alert_endpoint(service, environment, principal)
    if not endpoint or not endpoint.get('retry_env'):
        raise HTTPException(403, '当前身份或来源未启用重试。')
    if not reason.strip() or not reason.isprintable():
        raise HTTPException(422, '请填写重试原因。')
    try:
        return request_json(endpoint['url'], 'POST', f'/internal/v1/alerts/{alert_id}/retry',
                            bearer_env=endpoint['retry_env'],
                            json_body={'actor': principal.user_id, 'reason': reason.strip()})
    except ProviderError:
        raise HTTPException(409, '重试未确认，请刷新并核对派发状态。') from None

"""Operator-only read access to the registered Go alert receiver."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import AwareDatetime, BaseModel, Field, ValidationError, model_validator

from api.auth import Principal, get_current_principal
from fastapi import Body
from providers.fixtures import ProviderError
from providers.http import request_json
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

    @model_validator(mode='after')
    def validate_links(self):
        if (self.dispatch == 'completed') != (self.incident_id is not None):
            raise ValueError('Inconsistent dispatch receipt')
        if (self.status == 'resolved') != (self.ends_at is not None):
            raise ValueError('Inconsistent alert recovery')
        return self


class AlertPage(BaseModel):
    items: list[AlertRecord] = Field(max_length=20)
    next: UUID | None


@router.get('/alerts')
def list_alerts(response: Response, service: str = Query(min_length=1, max_length=80),
                environment: Literal['production', 'staging'] = Query(),
                status: AlertStatus | None = None, dispatch: DispatchStatus | None = None,
                after: UUID | None = None,
                principal: Principal = Depends(get_current_principal),
                workflow: WorkflowService = Depends(get_workflow_service)) -> AlertPage:
    response.headers['Cache-Control'] = 'no-store'
    if principal.role != 'operator':
        raise HTTPException(403, '仅运维人员可查看告警。')
    endpoint = workflow.services.alert_endpoint(service, environment, principal)
    if not endpoint:
        raise HTTPException(404, '当前身份没有该服务的告警来源。')

    params = {'source': endpoint['source'], 'service': service, 'environment': environment}
    if status:
        params['status'] = status
    if dispatch:
        params['dispatch'] = dispatch
    if after:
        params['after'] = str(after)
    try:
        data = request_json(endpoint['url'], 'GET', '/internal/v1/alerts',
                            params=params, bearer_env=endpoint['authorization_env'])
        return AlertPage.model_validate(data)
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

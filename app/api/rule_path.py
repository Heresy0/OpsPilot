"""接收已授权的 Alertmanager 通知，进入确定性规则路径。"""
import hmac
import os

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, ValidationError

from api.incidents import call
from repairs import repairs_enabled
from repairs.rule_path import AlertEvent, WorkerStartRule
from workflow.dependencies import WorkflowService, get_workflow_service


router = APIRouter(prefix='/api/v1/rule-path', tags=['rule-path'])
source_bearer = HTTPBearer(scheme_name='WorkerRuleSourceBearer', auto_error=False)


class AlertmanagerWebhook(BaseModel):
    alerts: list[AlertEvent] = Field(max_length=20)


def authorized_rule(credentials: HTTPAuthorizationCredentials | None = Depends(source_bearer)) -> WorkerStartRule:
    config = os.getenv('INCIDENT_WORKER_RULE')
    if not repairs_enabled() or not config:
        raise HTTPException(404, 'WORKER_RULE_DISABLED')
    token = os.getenv('INCIDENT_WORKER_RULE_TOKEN')
    if not token:
        raise HTTPException(503, 'WORKER_RULE_CONFIGURATION_INVALID')
    if credentials is None or not hmac.compare_digest(credentials.credentials.encode(), token.encode()):
        raise HTTPException(401, 'WORKER_RULE_SOURCE_UNAUTHORIZED', headers={'WWW-Authenticate': 'Bearer'})
    try:
        return WorkerStartRule.model_validate_json(config)
    except ValidationError:
        raise HTTPException(503, 'WORKER_RULE_CONFIGURATION_INVALID') from None


def dispatch(service: WorkflowService, rule: WorkerStartRule, alerts: list[AlertEvent]) -> dict:
    return {'items': [service.repairs.dispatch_worker_alert(rule, alert) for alert in alerts]}


@router.post('/alertmanager')
async def alertmanager(payload: AlertmanagerWebhook, rule: WorkerStartRule = Depends(authorized_rule),
                       service: WorkflowService = Depends(get_workflow_service)):
    return await call(dispatch, service, rule, payload.alerts)

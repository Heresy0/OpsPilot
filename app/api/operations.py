from typing import Literal
from uuid import UUID
from incidents.contracts import DiagnosisRequest
from storage import queue as queue_sql
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from api.auth import Principal, get_current_principal
from api.common import call
from providers.operations import directory, edit
from providers.http_client import request_json
from providers.errors import ProviderError
from workflow.dependencies import WorkflowService, get_workflow_service

router = APIRouter(prefix='/api/v1', tags=['operations'])


class Edit(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    service: str = Field(pattern=r'^[A-Za-z0-9_-]{1,80}$')
    environment: Literal['production', 'staging']
    version: str = Field(pattern=r'^[a-zA-Z0-9_.:+-]{1,40}$')
    enabled: bool
    revision: int | None = Field(ge=0)


@router.get('/services')
async def services(principal: Principal = Depends(get_current_principal),
                   backend: WorkflowService = Depends(get_workflow_service)):
    return {'items': await call(directory, backend, principal)}


@router.put('/services')
async def update(payload: Edit, principal: Principal = Depends(get_current_principal),
                 backend: WorkflowService = Depends(get_workflow_service)):
    return await call(edit, backend, principal, payload)


@router.post('/services/probe')
def probe(service: str, environment: str, principal: Principal = Depends(get_current_principal),
          backend: WorkflowService = Depends(get_workflow_service)):
    binding = next((b for b in backend.services._bindings if b.tenant_id == principal.tenant_id
                    and principal.user_id in b.users and b.service == service and b.environment == environment), None)
    if not binding or principal.role != 'operator':
        raise HTTPException(403, 'SCOPE_DENIED')
    results = {}
    for name, path in [('alerts','/internal/v1/alerts'),('prometheus','/api/v1/query'),('loki','/loki/api/v1/status/buildinfo')]:
        source = binding.alert_endpoint(principal) if name == 'alerts' else binding.observations.get(name)
        if not source:
            continue
        try:
            params = {'query':'vector(1)'} if name=='prometheus' else None
            if name == 'alerts':
                params = dict(service=service, environment=environment, source=source['source'])
            data = request_json(source['url'], 'GET', path, params=params,
                                bearer_env=source['authorization_env'] if name=='alerts' else None,
                                authorization_env=source.get('authorization_env') if name!='alerts' else None)
            results[name] = isinstance(data, dict) and (name=='loki' or data.get('status')=='success' or 'items' in data)
        except ProviderError:
            results[name] = False
    return results


def queue_service(backend: WorkflowService = Depends(get_workflow_service)):
    if not backend.queue:
        raise HTTPException(503, '诊断队列未启用。')
    return backend.queue


@router.get('/diagnosis-queue')
async def tasks(principal: Principal = Depends(get_current_principal),
                backend: WorkflowService = Depends(get_workflow_service)):
    if not backend.queue:
        return {'enabled':False,'items':[]}
    return {'enabled':True,'items':await call(backend.queue.list,principal)}


@router.post('/incidents/{incident_id}/queue',status_code=202)
async def enqueue(incident_id: UUID, payload: DiagnosisRequest, principal: Principal = Depends(get_current_principal),
                  queue=Depends(queue_service)):
    if principal.role != 'operator':
        raise HTTPException(403,'OPERATOR_REQUIRED')
    return await call(queue.submit,str(incident_id),principal,payload.model_dump())


@router.post('/diagnosis-queue/{job_id}/cancel')
async def cancel(job_id: UUID, principal: Principal = Depends(get_current_principal),queue=Depends(queue_service)):
    return await call(queue.cancel,job_id,principal)


@router.post('/services/automation')
async def pause(service: str,environment: str,paused: bool,principal: Principal = Depends(get_current_principal),
                queue=Depends(queue_service)):
    return await call(queue.pause,principal,service,environment,paused)


@router.get('/services/automation')
def policies(principal: Principal = Depends(get_current_principal),queue=Depends(queue_service)):
    items=[]
    with queue.pool.connection() as conn:
        for policy in queue.policies.values():
            if (principal.role,principal.tenant_id,principal.user_id) == ('operator',policy.tenant_id,policy.owner):
                items.append({**policy.model_dump(), 'paused':queue_sql.paused(conn,(
                    policy.tenant_id,policy.service,policy.environment))})
    return {'items':items}

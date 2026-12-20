"""故障事件工作台。服务、环境之外的路由信息只采用当前身份的登记。"""
from dataclasses import dataclass
from typing import Literal
from uuid import UUID
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, Field, field_validator

from api.alerts import _source
from api.auth import Principal, get_current_principal
from incidents.support import IncidentError
from providers.events import (EventDetail, EventModel, EventPage, EventResult, MemberPage, Name,
                              Positive, Severity, Timeline, control_event)
from workflow.dependencies import WorkflowService, get_workflow_service

router = APIRouter(prefix='/api/v1/events', tags=['events'])


class Action(EventModel):
    expected_revision: Positive
    request_key: Name
    reason: str = Field(min_length=1, max_length=240)

    @field_validator('reason')
    @classmethod
    def human_reason(cls, text):
        if not text.isprintable() or not text.strip():
            raise ValueError('请填写操作原因')
        return text.strip()


class Seal(Action):
    misgrouped: bool = Field(default=False, strict=True)


@dataclass
class Access:
    workflow: WorkflowService
    principal: Principal
    endpoint: dict
    route: dict
    params: set[str]

    def request(self, model, event_id=None, action='', body=None, **filters):
        if self.params.difference(filters):
            raise HTTPException(422, 'EVENT_QUERY_INVALID')
        suffix = f'/{event_id}' if event_id else ''
        if action:
            suffix += '/' + action
        try:
            return control_event(self.endpoint, self.route, suffix, model, event_id=event_id, body=body,
                                 filters={key: str(v) for key, v in filters.items() if v is not None})
        except IncidentError as exc:
            raise HTTPException(exc.status, exc.code) from None

    def statuses(self, items):
        confirmed = [row for row in items if row.incident_id]
        if not confirmed:
            return
        try:
            local = self.workflow.event_statuses([str(row.incident_id) for row in confirmed], self.principal)
        except Exception as exc:
            logging.getLogger('incident.api').error('event_status_unavailable | exception_type=%s', type(exc).__name__)
            raise HTTPException(503, 'EVENT_UPSTREAM_UNAVAILABLE') from None
        for row in confirmed:
            link = local.get(str(row.incident_id))
            if (not link or (link['event_id'], link['source'], link['service'], link['environment'], link['service_version'])
                    != (str(row.event_id), self.route['source'], row.service, row.environment, row.service_version)):
                raise HTTPException(502, 'EVENT_LINK_MISMATCH')
            row.business_status = link['business_status']


def access(request: Request, response: Response, service: Name, environment: Literal['production', 'staging'],
           principal: Principal = Depends(get_current_principal),
           workflow: WorkflowService = Depends(get_workflow_service)):
    response.headers['Cache-Control'] = 'no-store'
    if len(request.query_params.multi_items()) != len(request.query_params):
        raise HTTPException(422, 'EVENT_QUERY_INVALID')
    endpoint, route = _source(workflow, principal, service, environment)
    if not route:
        raise HTTPException(403, 'EVENT_SCOPE_DENIED')
    return Access(workflow, principal, endpoint, route, set(request.query_params) - {'service', 'environment'})


@router.get('')
def events(source: Access = Depends(access), status: Literal['firing', 'resolved'] | None = None,
           severity: Severity | None = None, start: AwareDatetime | None = None, end: AwareDatetime | None = None,
           after: UUID | None = None) -> EventPage:
    if start and end and start >= end:
        raise HTTPException(422, 'EVENT_QUERY_INVALID')
    page = source.request(EventPage, status=status, severity=severity, start=start and start.isoformat(),
                          end=end and end.isoformat(), after=after)
    if any((status and row.status != status) or (severity and row.severity != severity)
           or (start and row.opened_at < start) or (end and row.opened_at >= end) for row in page.items):
        raise HTTPException(502, 'EVENT_RESPONSE_INVALID')
    source.statuses(page.items)
    return page


@router.get('/{event_id}')
def event(event_id: UUID, source: Access = Depends(access)) -> EventDetail:
    detail = source.request(EventDetail, event_id)
    source.statuses([detail])
    return detail


@router.get('/{event_id}/alerts')
def members(event_id: UUID, after: UUID | None = None, source: Access = Depends(access)) -> MemberPage:
    return source.request(MemberPage, event_id, 'alerts', after=after)


@router.get('/{event_id}/timeline')
def timeline(event_id: UUID, after: int | None = Query(None, ge=1), source: Access = Depends(access)) -> Timeline:
    return source.request(Timeline, event_id, 'timeline', after=after)


def apply_action(source, event_id, action, payload, response):
    data = source.request(EventResult, event_id, action, dict(payload.model_dump(), actor=source.principal.user_id))
    if (data.revision != payload.expected_revision + 1 or (action == 'ticket' and not data.job_id)
            or data.created and (action != 'ticket' or data.replayed)):
        raise HTTPException(502, 'EVENT_RESPONSE_INVALID')
    if data.created:
        response.status_code = 202
    return data


@router.post('/{event_id}/ticket')
def ticket(event_id: UUID, payload: Action, response: Response, source: Access = Depends(access)) -> EventResult:
    return apply_action(source, event_id, 'ticket', payload, response)


@router.post('/{event_id}/seal')
def seal(event_id: UUID, payload: Seal, response: Response, source: Access = Depends(access)) -> EventResult:
    return apply_action(source, event_id, 'seal', payload, response)

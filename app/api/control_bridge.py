"""Internal, create-only incident delivery from the control plane."""

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
import re
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from api.auth import IDENTIFIER, Principal
from api.incidents import call
from incidents.contracts import IncidentCreate
from providers.events import TicketReason
from workflow.dependencies import WorkflowService, get_workflow_service


router = APIRouter(prefix='/internal/v1', include_in_schema=False)
bridge_bearer = HTTPBearer(scheme_name='ControlBridgeBearer', auto_error=False)
WINDOW_BEFORE = timedelta(minutes=15)
WINDOW_AFTER = timedelta(minutes=30)
EARLIEST_OCCURRENCE = datetime.min.replace(tzinfo=timezone.utc) + WINDOW_BEFORE
LATEST_OCCURRENCE = datetime.max.replace(tzinfo=timezone.utc) - WINDOW_AFTER
RFC3339 = re.compile(
    r'(\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2})'
    r'(\.\d{1,9})?([Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)', re.ASCII,
)


class AlertIncident(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)

    service: str = Field(min_length=1, max_length=80, pattern=r'^[A-Za-z0-9_-]+$')
    environment: Literal['staging', 'production']
    service_version: str = Field(min_length=1, max_length=40)
    alertname: str = Field(min_length=1, max_length=120)
    fingerprint: str = Field(min_length=1, max_length=128)
    starts_at: str = Field(min_length=20, max_length=35)
    severity: Literal['unknown', 'low', 'medium', 'high', 'critical']

    event_id: str | None = Field(default=None, pattern=r'^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$',
                                 exclude_if=lambda value: value is None)
    event_revision: int | None = Field(default=None, ge=1, le=2**63-1, exclude_if=lambda value: value is None)
    ticket_reason: TicketReason | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode='after')
    def validate_reference(self):
        keys = {'event_id', 'event_revision', 'ticket_reason'}
        if keys & self.model_fields_set and any(getattr(self, key) is None for key in keys):
            raise ValueError('event reference must be complete')
        return self

    def reference(self):
        if self.event_id:
            return self.model_dump(include={'event_id', 'event_revision', 'ticket_reason'})
        return None

    @field_validator('service_version', 'alertname', 'fingerprint')
    @classmethod
    def printable_field(cls, value):
        if value != value.strip() or not value.isprintable():
            raise ValueError('must be printable and have no leading or trailing whitespace')
        return value

    @field_validator('starts_at')
    @classmethod
    def normalize_timestamp(cls, value):
        match = RFC3339.fullmatch(value)
        if match is None:
            raise ValueError('starts_at must be an RFC3339 timestamp with timezone')
        second, fraction, offset = match.groups()
        try:
            utc = datetime.fromisoformat(second + offset.upper()).astimezone(timezone.utc)
        except (ValueError, OverflowError) as exc:
            raise ValueError('starts_at is outside the supported timestamp range') from exc
        if not EARLIEST_OCCURRENCE <= utc <= LATEST_OCCURRENCE:
            raise ValueError('starts_at must allow the incident window')
        # The incident stores microseconds, but delivery identity retains Go's nanosecond precision.
        fraction = (fraction or '').rstrip('0').rstrip('.')
        return utc.isoformat()[:-6] + fraction + 'Z'

    def incident_document(self):
        occurred_at = datetime.fromisoformat(self.starts_at)
        return IncidentCreate(
            service=self.service, environment=self.environment, service_version=self.service_version,
            title=f'监控告警 {self.alertname}',
            symptoms=f'Alertmanager 告警 {self.alertname} 于 {self.starts_at} 触发，告警指纹 {self.fingerprint}。',
            occurred_at=occurred_at, start=occurred_at - WINDOW_BEFORE,
            end=occurred_at + WINDOW_AFTER, reported_severity=self.severity,
        ).model_dump(mode='json')

    def delivery_digest(self):
        payload = json.dumps(self.model_dump(), sort_keys=True, ensure_ascii=False, separators=(',', ':'))
        return hashlib.sha256(payload.encode()).hexdigest()


# Auth reads only the in-memory route table and process environment. Avoid
# scheduling a thread for it on every delivery. Storage still runs via call().
async def authorized_bridge(credentials: HTTPAuthorizationCredentials | None = Depends(bridge_bearer),
                            service_backend: WorkflowService = Depends(get_workflow_service)):
    routes = getattr(service_backend, 'bridge_routes', ())
    if routes:
        for env, route in routes:
            expected = os.getenv(env, '')
            if expected and credentials and hmac.compare_digest(credentials.credentials.encode(), expected.encode()):
                return Principal(route['tenant_id'], route['owner']), route['service'], route['environment']
        raise HTTPException(401, 'CONTROL_BRIDGE_UNAUTHORIZED')
    token = os.getenv('OPSPILOT_BRIDGE_TOKEN', '')
    if not token:
        raise HTTPException(404, 'CONTROL_BRIDGE_DISABLED')
    if credentials is None or not hmac.compare_digest(credentials.credentials.encode(), token.encode()):
        raise HTTPException(401, 'CONTROL_BRIDGE_UNAUTHORIZED', headers={'WWW-Authenticate': 'Bearer'})
    tenant_id = os.getenv('OPSPILOT_BRIDGE_TENANT_ID', '')
    user_id = os.getenv('OPSPILOT_BRIDGE_USER_ID', '')
    service = os.getenv('OPSPILOT_BRIDGE_SERVICE', '')
    environment = os.getenv('OPSPILOT_BRIDGE_ENVIRONMENT', '')
    if not all(IDENTIFIER.fullmatch(value) for value in (tenant_id, user_id, service)) or environment not in {
        'staging', 'production',
    }:
        raise HTTPException(503, 'CONTROL_BRIDGE_CONFIGURATION_INVALID')
    return Principal(tenant_id, user_id), service, environment


@router.put('/alert-incidents/{incident_id}')
async def put_alert_incident(incident_id: UUID, payload: AlertIncident,
                             scope=Depends(authorized_bridge),
                             service: WorkflowService = Depends(get_workflow_service)):
    principal, allowed_service, allowed_environment = scope
    if (payload.service, payload.environment) != (allowed_service, allowed_environment):
        raise HTTPException(403, 'CONTROL_BRIDGE_SCOPE_FORBIDDEN')
    delivered_id = await call(service.put_alert_incident, str(incident_id), payload.incident_document(),
                              payload.delivery_digest(), principal, payload.alertname, payload.reference())
    return {'incident_id': delivered_id}

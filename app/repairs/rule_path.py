"""Scope the first preauthorized rule to one stopped staging worker."""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


WORKER_ALERT = 'IndexingWorkerUnavailable'
WORKER_ACTION = 'start_service'
ALERT_MAX_AGE = timedelta(minutes=5)
Identifier = Annotated[str, Field(pattern=r'^[A-Za-z0-9_-]{1,80}$')]
LabelName = Annotated[str, Field(pattern=r'^[A-Za-z_][A-Za-z0-9_]{0,79}$')]
LabelValue = Annotated[str, Field(max_length=240)]


class AlertEvent(BaseModel):
    model_config = ConfigDict(extra='ignore', populate_by_name=True)

    status: Literal['firing', 'resolved']
    fingerprint: Identifier
    starts_at: AwareDatetime = Field(alias='startsAt')
    labels: dict[LabelName, LabelValue] = Field(max_length=64)


class WorkerStartRule(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    tenant_id: Identifier
    user_id: Identifier
    service: Identifier
    service_version: Annotated[str, Field(min_length=1, max_length=40)]
    target: Identifier
    container_id: Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
    authorized_until: AwareDatetime
    alert_labels: dict[LabelName, LabelValue] = Field(min_length=1, max_length=12)

    def matches(self, alert: AlertEvent):
        return (alert.labels.get('alertname') == WORKER_ALERT
                and alert.labels.get('environment', 'staging') == 'staging'
                and all(alert.labels.get(name) == value for name, value in self.alert_labels.items()))

    @property
    def fingerprint(self):
        return hashlib.sha256(json.dumps(self.model_dump(mode='json'), sort_keys=True).encode()).hexdigest()

    @property
    def target_digest(self):
        return hashlib.sha256(self.container_id.encode()).hexdigest()

    def incident_id(self, alert: AlertEvent):
        source = json.dumps([self.tenant_id, self.service, 'staging', alert.fingerprint,
                             alert.starts_at.astimezone(timezone.utc).isoformat()])
        return str(uuid5(NAMESPACE_URL, 'it-incident-agent/worker-start/' + source))

    def incident_document(self, alert: AlertEvent, received_at: datetime):
        occurred = alert.starts_at.astimezone(timezone.utc)
        return {
            'title': '索引 Worker 不可用',
            'symptoms': f'收到 {WORKER_ALERT} 告警。告警指纹 {alert.fingerprint}。',
            'service': self.service, 'environment': 'staging', 'service_version': self.service_version,
            'purpose': 'diagnosis', 'reported_severity': 'high', 'impact': '', 'demo_case_id': None,
            'start': (occurred - timedelta(minutes=5)).isoformat(), 'occurred_at': occurred.isoformat(),
            'end': max(received_at, occurred).isoformat(),
        }

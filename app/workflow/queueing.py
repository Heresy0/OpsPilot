import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Thread
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter

from identity import Principal
from incidents.contracts import DiagnosisRequest
from incidents.support import IncidentError
from providers.errors import ProviderError
from providers.http_client import request_json
from storage import queue as sql
from workflow.admission import CapacityExceeded

logger = logging.getLogger('incident.queue')


class Policy(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    tenant_id: str
    owner: str
    service: str
    environment: str
    rule: str
    severities: list[str] = Field(min_length=1)
    # Omit the default so queued V1.1 authorizations compare byte-for-byte.
    allow_events: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)
    expires_at: AwareDatetime
    cooldown_seconds: int = Field(ge=0)
    daily_calls: int = Field(ge=6, le=10000)
    model_budget: int = Field(ge=6, le=16)
    tool_budget: int = Field(ge=1, le=24)


def load_policies(path, registry):
    if not path:
        return {}
    policies = {}
    for p in TypeAdapter(list[Policy]).validate_json(Path(path).read_bytes()):
        k = p.tenant_id, p.owner, p.service, p.environment, p.rule
        if k in policies or not registry.alert_endpoint(p.service,p.environment,Principal(p.tenant_id,p.owner,'operator')):
            raise ValueError('duplicate or unregistered automation policy')
        policies[k] = p
    return policies


def configured_capacity():
    return max(1, min(4, int(os.getenv('INCIDENT_MAX_CONCURRENCY', os.getenv('RESEARCH_MAX_CONCURRENCY', '2')))))


def queue_limits(capacity):
    limit = int(os.getenv('OPSPILOT_SERVICE_CONCURRENCY', '1'))
    maximum = int(os.getenv('OPSPILOT_MAX_PENDING', '100'))
    max_auto = int(os.getenv('OPSPILOT_SERVICE_MAX_AUTO_PENDING', '0'))
    if not 1 <= limit <= capacity:
        raise ValueError('OPSPILOT_SERVICE_CONCURRENCY exceeds capacity or is not positive')
    if not 1 <= maximum <= 10000:
        raise ValueError('OPSPILOT_MAX_PENDING must be 1..10000')
    if not 0 <= max_auto <= maximum:
        raise ValueError('OPSPILOT_SERVICE_MAX_AUTO_PENDING must be 0..OPSPILOT_MAX_PENDING')
    return limit, maximum, max_auto


class DiagnosisQueue:
    def __init__(self, service, capacity):
        self.service, self.capacity = service, capacity
        self.pool = service._store.pool
        self.limit, self.maximum, self.max_auto_pending = queue_limits(capacity)
        self.policies = load_policies(os.getenv('OPSPILOT_AUTOMATION_FILE'), service.base_services)
        self.stop = Event()
        self.thread = Thread(target=self.loop, daemon=True, name='opspilot-admission')

    def submit(self, iid, actor, execution):
        with self.pool.connection() as conn:
            return sql.enqueue(conn,self.service._store,iid,actor,execution,self.maximum)

    def automatic(self, conn, iid, actor, document, rule, *, inserted_revision=None, event=False):
        policy = self.policies.get((actor.tenant_id,actor.user_id,document['service'],document['environment'],rule))
        reason = None
        if not policy or (event and not policy.allow_events) or document['reported_severity'] not in policy.severities:
            reason = 'NOT_AUTHORIZED'
        elif policy.expires_at <= datetime.now(timezone.utc):
            reason = 'AUTHORIZATION_EXPIRED'
        request = {'request_key':'auto-'+iid}
        if policy:
            request = DiagnosisRequest(**request, execution_mode='live', model_budget=policy.model_budget,
                                       tool_budget=policy.tool_budget).model_dump()
        snapshot = policy.model_dump(mode='json') if policy else None
        if reason and inserted_revision is not None:
            sql.record_initial_skip(conn, iid, actor, document, inserted_revision, request, snapshot, rule, reason)
            return
        sql.enqueue(conn, self.service._store, iid, actor, request, self.maximum,
                    snapshot, rule, reason, self.max_auto_pending)

    def cancelled(self, rid):
        with self.pool.connection() as conn:
            return sql.cancel_requested(conn, rid)

    def verify(self, job, actor):
        if not job['rule']:
            return
        policy = self.policies.get((actor.tenant_id,actor.user_id,job['service'],job['environment'],job['rule']))
        if not policy or policy.model_dump(mode='json') != job['policy'] or policy.expires_at <= datetime.now(timezone.utc):
            raise IncidentError('AUTHORIZATION_CHANGED')
        if self.service._store.event_link(job['incident_id'], actor):
            if not policy.allow_events:
                raise IncidentError('EVENT_NOT_AUTHORIZED')
            # A single scoped read in start_diagnosis verifies every rule and
            # severity, and freezes the exact snapshot admitted by this lease.
            return
        source = self.service.services.alert_endpoint(job['service'], job['environment'], actor)
        if not source:
            raise IncidentError('SERVICE_DISABLED')
        response = request_json(source['url'],'GET','/internal/v1/alerts',
                params={'source':source['source'],'service':job['service'],'environment':job['environment'],
                        'incident_id':job['incident_id']},bearer_env=source['authorization_env'])
        items = response.get('items') if isinstance(response, dict) else None
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise ProviderError('PROVIDER_FORMAT_INVALID')
        if len(items) != 1 or items[0].get('name') != job['rule'] or items[0].get('severity') not in policy.severities:
            raise IncidentError('ALERT_MISMATCH')
        if items[0].get('status') == 'resolved':
            raise IncidentError('ALERT_RECOVERED')
        if items[0].get('status') != 'firing':
            raise ProviderError('PROVIDER_FORMAT_INVALID')
        if items[0].get('incident_id') != job['incident_id']:
            raise ProviderError('DELIVERY_NOT_CONFIRMED')

    def tick(self):
        with self.pool.connection() as conn:
            job = sql.claim(conn, self.limit, self.capacity)
        if not job:
            return False
        actor = Principal(job['tenant_id'],job['user_id'],'operator')
        try:
            self.verify(job, actor)
            self.service.start_diagnosis(job['incident_id'], job['execution'], actor, queue_claim=job)
            return True
        except (IncidentError, ProviderError, CapacityExceeded) as exc:
            code = getattr(exc,'code','CAPACITY')
            retry = code in ('CAPACITY','SERVICE_BUSY') or (isinstance(exc,ProviderError) and job['attempts']<6)
            state = 'waiting' if retry else ('skipped' if job['rule'] else 'failed')
            with self.pool.connection() as conn:
                sql.release_claim(conn, job, state=state, reason=code, retry=retry)
            return False

    def loop(self):
        while not self.stop.is_set():
            try:
                if self.tick():
                    continue
            except Exception as exc:
                logger.warning('queue delayed | type=%s',type(exc).__name__)
            self.stop.wait(.5)

    def list(self, actor):
        with self.pool.connection() as conn:
            return sql.list_jobs(conn, actor)

    def cancel(self, job_id, actor):
        with self.pool.connection() as conn:
            return sql.cancel(conn, job_id, actor)

    def pause(self, actor, service, environment, value):
        if not self.service.services.alert_endpoint(service,environment,actor):
            raise IncidentError('OWNER_REQUIRED',403)
        with self.pool.connection() as conn:
            sql.set_paused(conn, actor, service, environment, value)
        return {'paused':value}

    def metrics(self):
        with self.pool.connection() as conn:
            r = sql.queue_stats(conn)
        seconds, count = sql.lock_stats()
        return (f"opspilot_queue_depth {r['depth']}\n"
                f"opspilot_queue_oldest_seconds {r['oldest']}\n"
                f"opspilot_queue_lock_seconds_total {seconds:.6f}\n"
                f"opspilot_queue_lock_requests_total {count}\n"
                f"opspilot_queue_service_capped_total {r['capped']}\n"
                f"opspilot_budget_rejections_total {r['rejected']}\n")

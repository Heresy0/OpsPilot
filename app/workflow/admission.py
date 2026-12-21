"""手工诊断和队列任务共用的准入、配置冻结与执行池提交。"""
from copy import deepcopy
from uuid import uuid4

from incidents.support import IncidentError
from observability.telemetry import METRICS
from providers.errors import ProviderError
from runtime.context import RunContext
from storage.recovery import digest
from workflow.event_context import freeze_event


class CapacityExceeded(RuntimeError):
    pass


def _prepare(service, incident, execution, principal, event_snapshot, queue_claim):
    model_config = deepcopy(service._base_config)
    provider_registry = deepcopy(service.services)
    if service.queue and not incident.get('demo_case_id'):
        try:
            provider_registry.resolve(incident, principal)
        except ProviderError:
            raise IncidentError('SERVICE_DISABLED_OR_CHANGED') from None
    metadata = service._incident.metadata(execution, incident=incident, principal=principal,
                                         registry=provider_registry, config=model_config)
    if event_snapshot:
        metadata.update(event_snapshot=event_snapshot, event_ticket_revision=incident['revision'])
        metadata['run_spec']['event_snapshot_sha256'] = digest(event_snapshot)
    if execution.get('followup'):
        scope = service._incident.scope({'incident_snapshot': incident,
            'tenant_id': principal.tenant_id, 'user_id': principal.user_id,
            '_provider_registry': provider_registry})
        metadata['followup_allowed_services'] = [scope.service, *scope.allowed_dependencies]
    if metadata['run_spec']['engine_id'] != 'autonomous_v2':
        raise IncidentError('DIAGNOSIS_NOT_ADMITTED: ' + metadata['run_spec']['rollout']['reason'], status=409)
    if service.queue:
        metadata.update(queue_claim=queue_claim, service_limit=service.queue.limit)
    return metadata, model_config, provider_registry


def admit(service, iid, execution, principal, *, queue_claim=None):
    """先按请求键核查重放，再冻结事件并占用执行容量。"""

    def replay():
        old = service._store.find_diagnosis(iid, execution["request_key"], principal)
        if old and old["config"]["execution"] != execution:
            raise IncidentError("REQUEST_KEY_REUSED")
        return (old["run_id"], True) if old else None

    with service._admission_lock:
        if service._closed:
            raise CapacityExceeded("诊断服务正在关闭。")
        incident = service.get_incident(iid, principal)
        if existing := replay():
            return existing
        if incident["business_status"] in {"investigating", "resolved"}:
            raise IncidentError("INCIDENT_LOCKED")
    # Control-plane I/O must not hold the process-wide admission lock or
    # a ticket transaction. The store rechecks the incident revision.
    event_snapshot = None
    if incident.get('event_id'):
        event_snapshot = freeze_event(service, principal, incident, queue_claim)
    with service._admission_lock:
        if service._closed:
            raise CapacityExceeded("诊断服务正在关闭。")
        if not service._capacity.acquire(blocking=False):
            # Another caller may have admitted the same key during the snapshot read.
            if existing := replay():
                return existing
            raise CapacityExceeded("执行池已满，请稍后重试。")
        run_id, created, active = str(uuid4()), False, False
        try:
            metadata, model_config, provider_registry = _prepare(
                service, incident, execution, principal, event_snapshot, queue_claim)
            run_id, created, config = service._store.begin_diagnosis(iid, run_id, execution, principal, metadata)
            if not created:
                service._capacity.release()
                return run_id, True
            request = {"task_type": "incident", "execution": config["execution"], "incident_snapshot": config["incident_snapshot"],
                "query": config["incident_snapshot"]["symptoms"], "thread_id": iid,
                "tenant_id": principal.tenant_id, "user_id": principal.user_id,
                "run_spec": config.get('run_spec', {}),
                **({'event_snapshot': config['event_snapshot']} if 'event_snapshot' in config else {}),
                **({'followup_context': config['followup_context']} if 'followup_context' in config else {}),
                # 凭据仅保存在进程内存中，持久化和公开的运行配置均不包含凭据。
                "_model_config": model_config, "_provider_registry": provider_registry}
            with METRICS.lock:
                METRICS.active += 1
                active = True
            with service._scheduled_lock:
                service._scheduled.add(run_id)
            service._executor.submit(service._execute, run_id, request)
        except Exception:
            with service._scheduled_lock:
                service._scheduled.discard(run_id)
            if active:
                with METRICS.lock:
                    METRICS.active -= 1
            try:
                if created:
                    adapter = service._incident
                    context = RunContext(run_id, limits=adapter.limits(request), scope=adapter.scope(request))
                    service._store.finish(run_id, adapter.failure(request, context, "INTERNAL_ERROR"))
            finally:
                service._capacity.release()
            raise
        return run_id, False

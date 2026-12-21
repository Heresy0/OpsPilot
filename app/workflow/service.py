import asyncio
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore, Lock, Event, Thread
from typing import AsyncIterator

from config.incident import IncidentConfig
from runtime.context import RunContext, ExecutionError, activate
from observability.telemetry import METRICS
from storage.runs import PostgresRunStore
from workflow.admission import admit

logger = logging.getLogger("incident.workflow")


class WorkflowService:
    def __init__(self, config_path, *, store=None, config=None, max_concurrency=None, incident_model_factory=None,
                 service_registry=None, repair_executors=None, incident_engine=None, incident_rollout=None,
                 checkpoint_recovery=None):
        self.incident_engine = incident_engine or os.getenv('INCIDENT_ENGINE', 'autonomous_v2')
        if self.incident_engine != 'autonomous_v2':
            raise ValueError('Only autonomous_v2 is active; restore rollback/pre-legacy-retirement-20261018 for the retired engine.')
        self._config_path = config_path
        self._store_lock = Lock()
        self._base_config = config
        self._store = store
        self._store_started = False
        self._admission_lock = Lock()
        from workflow.rollout import RolloutPolicy
        self.incident_rollout = (RolloutPolicy.parse(incident_rollout) if incident_rollout is not None
                                 else RolloutPolicy.from_environment())
        self._closed = False
        mode = os.getenv('INCIDENT_CHECKPOINT_MODE', 'off')
        if mode not in {'off', 'postgres_v1'}:
            raise ValueError('INCIDENT_CHECKPOINT_MODE must be off or postgres_v1')
        self.checkpoint_recovery = checkpoint_recovery if checkpoint_recovery is not None else mode == 'postgres_v1'
        self._recovery_stop, self._recovery_thread = Event(), None
        self._scheduled_lock, self._scheduled = Lock(), set()
        from providers.registry import ServiceRegistry
        self.services = service_registry if service_registry is not None else ServiceRegistry.from_environment()
        from providers.operations import bridge_routes
        self.base_services = self.services
        self.bridge_routes = bridge_routes(self.services)
        from repairs.service import RepairService
        self.repairs = RepairService(self, repair_executors)
        from workflow.queueing import configured_capacity
        capacity = max_concurrency or configured_capacity()
        self._capacity = BoundedSemaphore(capacity)
        self.capacity = capacity
        self.queue = None
        self._executor = ThreadPoolExecutor(max_workers=capacity, thread_name_prefix="workflow")
        from workflow.execution import IncidentAdapter
        self._incident = IncidentAdapter(self, incident_model_factory)

    def configure_incident_rollout(self, policy):
        """由运维人员更新准入策略，已接收的请求继续使用原来冻结的运行规格。"""
        from workflow.rollout import RolloutPolicy
        selected = RolloutPolicy.parse(policy)
        with self._admission_lock:
            self.incident_rollout = selected

    def start(self):
        with self._store_lock:
            if self._store_started:
                return
            if self._base_config is None:
                self._base_config = IncidentConfig.from_file(self._config_path)
            if self._store is None:
                self._store = PostgresRunStore(self._base_config.postgres_dsn)
            if isinstance(self._store, PostgresRunStore):
                from providers.operations import latest, edited_registry
                with self._store.pool.connection() as conn:
                    rows = latest(conn)
                    if rows:
                        self.services = edited_registry(self.base_services, rows)[0]
            if self.checkpoint_recovery and not isinstance(self._store, PostgresRunStore):
                raise ValueError('Checkpoint recovery requires PostgreSQL; no in-memory fallback')
            recovery = isinstance(self._store, PostgresRunStore) and (self.checkpoint_recovery or bool(self._store.recoverable()))
            if recovery:
                self._store.setup_checkpoints()
            count = self._store.fail_interrupted()
            self._store.recover_repairs()
            if os.getenv('OPSPILOT_QUEUE') == '1' and isinstance(self._store, PostgresRunStore):
                from workflow.queueing import DiagnosisQueue
                self.queue = DiagnosisQueue(self, self.capacity)
            if count:
                logger.warning("interrupted_runs_marked_failed | count=%d", count)
            self._store_started = True
            if self.queue:
                self.queue.thread.start()
            if recovery:
                self._recovery_thread = Thread(target=self._recover_loop, name='incident-recovery', daemon=True)
                self._recovery_thread.start()

    def close(self):
        with self._admission_lock:
            self._closed = True
        self._recovery_stop.set()
        if self.queue:
            self.queue.stop.set()
            self.queue.thread.join(timeout=15)
        if self._recovery_thread:
            self._recovery_thread.join(timeout=5)
        self._executor.shutdown(wait=True, cancel_futures=False)
        if self._store:
            self._store.close()

    def _submit(self, run_id, request):
        """新任务和恢复任务共用执行计数。提交成功后由 _execute 负责扣减。"""
        with METRICS.lock:
            METRICS.active += 1
        try:
            self._executor.submit(self._execute, run_id, request)
        except Exception:
            with METRICS.lock:
                METRICS.active -= 1
            raise

    def _execute(self, run_id, request):
        adapter = self._incident
        recoverable = False
        context = None
        try:
            from workflow import recovery
            recoverable = recovery.enabled(request)
            if recoverable:
                result = recovery.execute(self, run_id, request)
                if result is not None:
                    METRICS.finish_run(result['status'], result.get('run_summary', {}))
                return
            events = self._store.events(run_id)

            def emit(event):
                events.append(self._store.append(run_id, event))

            context = RunContext(run_id, limits=adapter.limits(request), emit=emit, scope=adapter.scope(request))
            if self.queue:
                context.cancelled = lambda: self.queue.cancelled(run_id)
            with activate(context):
                try:
                    result = adapter.execute(request, context, events)
                except Exception as exc:
                    code = exc.code if isinstance(exc, ExecutionError) else "INTERNAL_ERROR"
                    logger.error("run_failed | run_id=%s exception_type=%s", run_id, type(exc).__name__)
                    result = adapter.failure(request, context, code)
                self._store.finish(run_id, result)
                METRICS.finish_run(result["status"], result.get("run_summary", {}))
        except Exception as exc:
            if recoverable:
                logger.error('recoverable_run_paused | run_id=%s exception_type=%s', run_id, type(exc).__name__)
                return
            logger.error("run_finish_storage_failed | run_id=%s exception_type=%s", run_id, type(exc).__name__)
            try:
                if context is None:
                    context = RunContext(run_id, limits=adapter.limits(request))
                self._store.finish(run_id, adapter.failure(request, context, "INTERNAL_ERROR"))
            except Exception:
                logger.error("run_recovery_storage_failed | run_id=%s", run_id)
        finally:
            with self._scheduled_lock:
                self._scheduled.discard(run_id)
            with METRICS.lock:
                METRICS.active -= 1
            self._capacity.release()

    def _recover_loop(self):
        from workflow.recovery import execution_request
        while not self._recovery_stop.wait(2):
            if self._closed:
                return
            try:
                for row in self._store.recoverable():
                    run_id = row['run_id']
                    with self._scheduled_lock:
                        if run_id in self._scheduled or self._closed:
                            continue
                        if not self._capacity.acquire(blocking=False):
                            break
                        self._scheduled.add(run_id)
                    try:
                        self._submit(run_id, execution_request(row, self))
                    except Exception:
                        with self._scheduled_lock:
                            self._scheduled.discard(run_id)
                        self._capacity.release()
                        raise
            except Exception as exc:
                logger.warning('recovery_scan_delayed | exception_type=%s', type(exc).__name__)

    def get_run(self, run_id, principal=None):
        self.start()
        return self._store.get(run_id, principal)

    def create_incident(self, document, principal):
        self.start()
        from providers.bound import validate_demo
        validate_demo(document, principal)
        return self._store.create_incident(document, principal)

    def put_alert_incident(self, iid, document, delivery_digest, principal, rule=None, event=None):
        from incidents.support import IncidentError
        binding = next((entry for entry in self.services.catalog(principal)
                        if (entry['service'], entry['environment']) == (document['service'], document['environment'])), None)
        if binding is None:
            raise IncidentError('CONTROL_BRIDGE_SCOPE_FORBIDDEN', 403)
        self.start()
        opts = {}
        route = next((r for _, r in self.bridge_routes
                      if (r['tenant_id'], r['owner'], r['service'], r['environment']) ==
                      (principal.tenant_id, principal.user_id, document['service'], document['environment'])), None)
        previous = bool(route and document['service_version'] in route.get('previous_versions', []))
        if event:
            if not route or rule not in route['rules']:
                raise IncidentError('CONTROL_BRIDGE_SCOPE_FORBIDDEN', 403)
            opts['event'] = {**event, 'source': route['source']}
        if self.queue and rule and not previous:
            opts['on_created'] = lambda conn, revision: self.queue.automatic(
                conn, iid, principal, document, rule, inserted_revision=revision, event=bool(event))
        return self._store.put_alert_incident(iid, document, delivery_digest, principal,
                                              version_matches=previous or binding['service_version'] == document['service_version'], **opts)

    def event_statuses(self, ids, principal):
        self.start()
        return self._store.event_statuses(ids, principal)

    def list_incidents(self, principal, offset=0, limit=20):
        self.start()
        return self._store.list_incidents(principal, offset, limit)

    def get_incident(self, iid, principal):
        self.start()
        from incidents.support import IncidentError
        row = self._store.get_incident(iid, principal)
        if not row:
            raise IncidentError("INCIDENT_NOT_FOUND", 404)
        return row

    def patch_incident(self, iid, document, revision, principal):
        self.get_incident(iid, principal)
        from providers.bound import validate_demo
        validate_demo(document, principal)
        return self._store.patch_incident(iid, document, revision, principal)

    def start_diagnosis(self, iid, execution, principal, *, queue_claim=None):
        return admit(self, iid, execution, principal, queue_claim=queue_claim)

    def start_followup(self, iid, payload, principal):
        from incidents.contracts import FollowupDiagnosisRequest
        execution = FollowupDiagnosisRequest.model_validate(payload).model_dump(mode='json')
        return self.start_diagnosis(iid, execution, principal)

    def list_diagnoses(self, iid, principal, offset=0, limit=20):
        self.get_incident(iid, principal)
        return self._store.list_diagnoses(iid, principal, offset, limit)

    def confirm_incident(self, iid, payload, principal):
        from incidents.support import IncidentError
        if principal.role != "operator":
            raise IncidentError("OPERATOR_REQUIRED", 403)
        incident = self.get_incident(iid, principal)
        if incident.get('purpose') == 'status_check':
            raise IncidentError('STATUS_CHECK_NOT_RESOLVABLE', 422)
        self.start()
        if incident.get('event_id') and incident['business_status'] != 'resolved':
            from providers.events import seal_for_resolution
            if incident['business_status'] == 'investigating':
                raise IncidentError('INCIDENT_LOCKED')
            if incident['revision'] != payload['revision'] or incident['latest_run_id'] != payload['run_id']:
                raise IncidentError('REVISION_OR_RUN_CONFLICT')
            link = self._store.event_link(iid, principal)
            if not link:
                raise IncidentError('EVENT_LINK_MISMATCH')
            seal_for_resolution(self, principal, link, payload['request_key'])
        return self._store.confirm_incident(iid, payload, principal)

    async def wait_result(self, run_id, principal=None):
        while True:
            run = await asyncio.to_thread(self.get_run, run_id, principal)
            if not run:
                raise KeyError(run_id)
            if run["status"] != "running":
                return run["result"]
            await asyncio.sleep(.15)

    async def events(self, run_id, after_seq=0, principal=None) -> AsyncIterator[dict]:
        while True:
            batch = await asyncio.to_thread(self._store.events, run_id, after_seq, 100, principal)
            for event in batch:
                after_seq = event["seq"]
                yield event
            run = await asyncio.to_thread(self.get_run, run_id, principal)
            if not run:
                return
            if run["status"] != "running" and len(batch) < 100:
                # 读取状态后再读一次事件，终态事件可能在两次读取之间提交。
                tail = await asyncio.to_thread(self._store.events, run_id, after_seq, 100, principal)
                if not tail:
                    return
                for event in tail:
                    after_seq = event["seq"]
                    yield event
            else:
                await asyncio.sleep(.2)

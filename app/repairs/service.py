"""保存提案，经运维人员审批后执行一次，并在限定范围内验证。"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import time
from uuid import uuid4
from threading import BoundedSemaphore, Lock
from api.auth import Principal
from incidents.support import IncidentError, now
from providers.fixtures import ProviderError
from pydantic import ValidationError
from repairs import repairs_enabled
from repairs.contracts import ACTIONS, RepairProposal, RepairApprovalDetails
from repairs.executors import DockerExecutor, DockerCLIExecutor, DockerLifecycleHTTPExecutor, DockerLifecycleCLIExecutor
from repairs.application import ApplicationHTTPExecutor
from repairs.rule_path import ALERT_MAX_AGE, WORKER_ACTION
from storage.repairs import guard_active
from repairs.verification import SymptomVerifier, stale_reason, validate_checks


class RepairService:
    @staticmethod
    def _require_enabled():
        if not repairs_enabled():
            raise IncidentError('REPAIRS_DISABLED', 403)

    def __init__(self, workflow, executors=None, symptom_verifier=None):
        self.workflow = workflow
        self.executors = dict(executors) if executors is not None else {
            'docker_http': DockerExecutor(), 'docker_cli': DockerCLIExecutor(),
            'docker_lifecycle_http': DockerLifecycleHTTPExecutor(),
            'docker_lifecycle_cli': DockerLifecycleCLIExecutor(), 'application_http': ApplicationHTTPExecutor()}
        self.capacity = BoundedSemaphore(2)
        self.worker_rule_lock = Lock()
        self.container_lock = Lock()
        self.active_containers = set()
        self.symptom_verifier = symptom_verifier or SymptomVerifier()

    def _transaction(self, iid, principal, mutation):
        self.workflow.start()
        published = []
        def tracked(incident, plans):
            prior = {plan['id']: len(plan.get('events', [])) for plan in plans}
            result = mutation(incident, plans)
            for plan in plans:
                for event in plan.get('events', [])[prior.get(plan['id'], 0):]:
                    published.append({'type': 'repair_stage', 'stage': event['type'],
                        'action': plan.get('proposal', {}).get('action', 'unknown'),
                        'incident_id': iid, 'plan_id': plan['id'], 'seq': event['seq']})
            return result
        result = self.workflow._store.repair_transaction(iid, principal, tracked)
        from observability.telemetry import record_event
        for event in published:
            record_event(event)
        return result

    @staticmethod
    def _operator(principal):
        if principal.role != 'operator':
            raise IncidentError('OPERATOR_REQUIRED', 403)

    def _target(self, incident, principal, action, target_name):
        binding = self.workflow.services.resolve(incident, principal)
        target = deepcopy(binding.repairs.get(target_name))
        if not target or action not in target.get('actions', []):
            raise IncidentError('REPAIR_TARGET_DENIED', 403)
        executor = self.executors.get(target.get('executor'))
        if executor is None or action not in executor.actions:
            raise IncidentError('ACTION_UNSUPPORTED', 422)
        for key, default, maximum in (('verification_attempts', 3, 6), ('verification_interval_seconds', 1, 10)):
            value = target.get(key, default)
            if type(value) is not int or not 1 <= value <= maximum:
                raise IncidentError('REPAIR_VERIFICATION_CONFIG_INVALID', 422)
        validate_checks(binding, target)
        return binding, target, executor

    def capabilities(self, binding):
        if not repairs_enabled():
            return []
        items = []
        for target_name, config in binding.repairs.items():
            executor = self.executors.get(config.get('executor'))
            if executor is None:
                continue
            try:
                checks = validate_checks(binding, config)
                if executor.live and not checks:
                    continue
            except ProviderError:
                continue
            for action in config.get('actions', []):
                if action in executor.actions and action in ACTIONS:
                    item = {'action': action, 'target': target_name, **ACTIONS[action],
                        'max_replicas': config.get('max_replicas', 1), 'versions': config.get('versions', []),
                        'success_condition': executor.verification, 'requires_approval': True,
                        'symptom_checks': deepcopy(checks)}
                    if action == 'reload_config':
                        item['configured_parameters'] = {'config_version':config.get('desired_config_version')}
                    items.append(item)
        return items

    def incident_capabilities(self, iid, principal):
        incident = self.workflow.get_incident(iid, principal)
        if not repairs_enabled() or incident.get('demo_case_id') or incident.get('event_id'):
            return []
        binding = self.workflow.services.resolve(incident, principal)
        return self.capabilities(binding)

    def from_recommendation(self, iid, payload, principal):
        self._require_enabled()
        run = self.workflow.get_run(payload['run_id'], principal)
        self._eligible_engine(run)
        if not run or run['config'].get('incident_id') != iid:
            raise IncidentError('REPAIR_REQUIRES_REVIEWED_DIAGNOSIS')
        actions = (run.get('result') or {}).get('output', {}).get('recommended_actions', [])
        index = payload['action_index']
        if index >= len(actions) or not actions[index].get('repair') or not actions[index]['requires_approval']:
            raise IncidentError('NO_EXECUTABLE_RECOMMENDATION', 422)
        recommendation = actions[index]
        if recommendation.get('kind') not in {None, 'unspecified', 'registered_repair'}:
            raise IncidentError('NO_EXECUTABLE_RECOMMENDATION', 422)
        try:
            details = RepairApprovalDetails.model_validate({key: recommendation.get(key)
                for key in ('condition', 'risk', 'expected_result')}).model_dump()
        except ValidationError:
            raise IncidentError('REPAIR_RECOMMENDATION_INCOMPLETE', 422) from None
        return self._propose(iid, {**recommendation['repair'], 'request_key': payload['request_key'],
            'revision': payload['revision'], 'run_id': payload['run_id'], 'reason': recommendation['action'],
            'approval_details': details}, principal,
            recommendation_source={'run_id': payload['run_id'], 'action_index': index})

    @staticmethod
    def _current(incident, proposal):
        if (incident['revision'] != proposal['revision'] or incident['latest_run_id'] != proposal['run_id']
                or incident['business_status'] in {'investigating', 'resolved'}):
            raise IncidentError('REPAIR_SOURCE_CHANGED')

    @staticmethod
    def _event(plan, kind, **fields):
        plan['events'].append({'type': kind, 'at': now(), 'seq': len(plan['events']) + 1, **fields})

    def _plan(self, iid, payload, binding, target, executor, checks, expires_at, *,
              recommendation_source=None, rule_source=None, source_authorization=None):
        action = payload['action']
        plan = {'id': str(uuid4()), 'incident_id': iid, 'proposal': payload, 'status': 'pending_approval',
                'binding_fingerprint': binding.fingerprint, 'executor': executor.name, 'live': executor.live,
                'impact': ACTIONS[action]['impact'], 'rollback': ACTIONS[action]['rollback'],
                'success_condition': executor.verification, 'created_at': now(),
                'verification_budget': {'attempts': target.get('verification_attempts', 3),
                                        'interval_seconds': target.get('verification_interval_seconds', 1),
                                        'execution_seconds': 180},
                'symptom_checks': checks, 'expires_at': expires_at.isoformat(), 'events': []}
        if recommendation_source is not None:
            plan['recommendation_source'] = deepcopy(recommendation_source)
        if source_authorization is not None:
            plan['source_authorization'] = source_authorization
        if rule_source is not None:
            plan.update(rule_source=rule_source, status='approved')
        if action == 'reload_config':
            plan['configured_parameters'] = {'config_version': target['desired_config_version']}
        plan['digest'] = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
        self._event(plan, 'rule_authorized' if rule_source is not None else 'proposed')
        return plan

    def _worker_target(self, incident, principal, rule):
        if (incident['service'], incident['environment'], incident['service_version'], incident.get('demo_case_id')) != (
                rule.service, 'staging', rule.service_version, None):
            raise IncidentError('RULE_SCOPE_CHANGED', 403)
        binding, target, executor = self._target(incident, principal, WORKER_ACTION, rule.target)
        if (target.get('container_id') != rule.container_id or not executor.live
                or executor.name not in {'docker_lifecycle_cli', 'docker_lifecycle_http'}):
            raise IncidentError('RULE_TARGET_DENIED', 403)
        checks = validate_checks(binding, target)
        if not any(check['metric'] == 'workers_active' and check['operator'] == 'gte' and check['threshold'] == 1 for check in checks):
            raise IncidentError('RULE_WORKER_CHECK_REQUIRED', 422)
        return binding, target, executor, checks

    def dispatch_worker_alert(self, rule, alert):
        """Use one rule-owned incident per alert occurrence and the shared repair transaction."""
        self._require_enabled()
        if not rule.matches(alert):
            return {'status': 'unmatched', 'fingerprint': alert.fingerprint}
        if alert.status == 'resolved':
            return {'status': 'resolved', 'fingerprint': alert.fingerprint}
        if not self.worker_rule_lock.acquire(blocking=False):
            raise IncidentError('RULE_PATH_BUSY', 429)
        try:
            return self._dispatch_worker_alert(rule, alert)
        finally:
            self.worker_rule_lock.release()

    def _dispatch_worker_alert(self, rule, alert):
        principal = Principal(rule.tenant_id, rule.user_id, 'operator')
        iid = rule.incident_id(alert)
        self.workflow.start()
        store = self.workflow._store
        existing = store.get_incident(iid, principal)
        if existing and existing.get('event_id'):
            raise IncidentError('EVENT_REPAIR_BLOCKED', 403)
        prior = next((plan for plan in store.get_repairs(iid, principal) if 'rule_source' in plan), None) if existing else None
        response = {'fingerprint': alert.fingerprint}
        if prior and 'execution_key' in prior:
            return self._rule_receipt(prior, alert, replayed=True)

        received = datetime.now(timezone.utc)
        expires = min(alert.starts_at + ALERT_MAX_AGE, rule.authorized_until)
        if received >= rule.authorized_until:
            return {**response, 'status': 'blocked', 'code': 'RULE_AUTHORIZATION_EXPIRED'}
        if received >= expires or alert.starts_at > received + timedelta(seconds=30):
            return {**response, 'status': 'stale'}
        if store.worker_rule_requires_review(rule.target_digest):
            return {**response, 'status': 'blocked', 'code': 'RULE_PREVIOUS_ATTEMPT_REQUIRES_REVIEW'}

        document = rule.incident_document(alert, received)
        self._worker_target(document, principal, rule)
        store.create_incident(document, principal, incident_id=iid)

        def create(incident, plans):
            old = next((plan for plan in plans if 'rule_source' in plan), None)
            if old:
                return old
            guard_active(plans)
            payload = {'request_key': iid, 'revision': 1, 'run_id': None, 'action': WORKER_ACTION,
                       'target': rule.target, 'parameters': {}, 'evidence_ids': [], 'reason': document['symptoms']}
            self._current(incident, payload)
            binding, target, executor, checks = self._worker_target(incident, principal, rule)
            origin = {'fingerprint': alert.fingerprint, 'starts_at': alert.starts_at.isoformat(),
                      'policy_digest': rule.fingerprint, 'target_digest': rule.target_digest}
            plan = self._plan(iid, payload, binding, target, executor, checks, expires, rule_source=origin)
            plans.append(plan)
            return plan

        plan = self._transaction(iid, principal, create)
        result = self.execute(iid, plan['id'], {'request_key': iid}, principal, rule=rule)
        return self._rule_receipt(result, alert, replayed=False)

    @staticmethod
    def _rule_receipt(plan, alert, *, replayed):
        result = {'fingerprint': alert.fingerprint, 'status': plan['status'], 'incident_id': plan['incident_id'],
                  'plan_id': plan['id'], 'replayed': replayed}
        code = next((event['code'] for event in reversed(plan['events']) if 'code' in event), None)
        if code:
            result['code'] = code
        return result

    def propose(self, iid, payload, principal):
        return self._propose(iid, payload, principal)

    @staticmethod
    def _eligible_engine(run, *, manual=False):
        if run and run.get('config', {}).get('event_snapshot'):
            raise IncidentError('EVENT_REPAIR_BLOCKED', 403)
        if run and (run.get('config', {}).get('run_spec', {}).get('engine_id') == 'autonomous_v2'
                    or (run.get('result') or {}).get('engine_id') == 'autonomous_v2'
                    or (run.get('result') or {}).get('repair_eligible') is False):
            if manual:
                from repairs.source import authorize_manual_source
                authorization = authorize_manual_source(run)
                if authorization:
                    return authorization
            raise IncidentError('REPAIR_ENGINE_NOT_ELIGIBLE', 422)

    def _propose(self, iid, payload, principal, *, recommendation_source=None):
        self._require_enabled()
        payload = RepairProposal.model_validate(payload).model_dump(exclude_none=True)
        if payload['action'] in {'start_service', 'resume_service', 'reload_config', 'resume_consumer', 'refresh_cache'} and not payload.get('approval_details'):
            raise IncidentError('REPAIR_RECOMMENDATION_INCOMPLETE', 422)
        run = self.workflow.get_run(payload['run_id'], principal)
        authorization = self._eligible_engine(run, manual=recommendation_source is None)
        if authorization and not payload.get('approval_details'):
            raise IncidentError('REPAIR_RECOMMENDATION_INCOMPLETE', 422)
        if run and (run.get('result') or {}).get('purpose') == 'status_check':
            raise IncidentError('REPAIR_REQUIRES_INCIDENT_DIAGNOSIS', 422)
        if (not run or run['status'] != 'completed' or run['config'].get('incident_id') != iid
                or (run.get('result') or {}).get('review_status') != 'passed'):
            raise IncidentError('REPAIR_REQUIRES_REVIEWED_DIAGNOSIS')
        visible = {item['evidence_id'] for item in run['result'].get('evidence', []) if item.get('kind') == 'observation'}
        if not set(payload['evidence_ids']).issubset(visible):
            raise IncidentError('REPAIR_EVIDENCE_INVALID', 422)
        if authorization and (not set(payload['evidence_ids']).issubset(authorization['evidence_ids'])
                or not set(payload['evidence_ids']).intersection(authorization['mechanism_evidence_ids'])):
            raise IncidentError('REPAIR_EVIDENCE_INVALID', 422)
        def create(incident, plans):
            old = next((p for p in plans if p['proposal']['request_key'] == payload['request_key']), None)
            if old:
                if (old['proposal'] != payload
                        or old.get('recommendation_source') != recommendation_source):
                    raise IncidentError('REQUEST_KEY_REUSED')
                return old
            guard_active(plans)
            self._current(incident, payload)
            if len(plans) >= 100:
                raise IncidentError('REPAIR_PLAN_LIMIT')
            binding, target, executor = self._target(incident, principal, payload['action'], payload['target'])
            if authorization and binding.fingerprint != run['config']['run_spec']['provider_binding_sha256']:
                raise IncidentError('REPAIR_CONFIGURATION_CHANGED')
            if executor.live and (incident.get('demo_case_id')
                    or run['config']['execution']['execution_mode'] != 'live'):
                raise IncidentError('SYNTHETIC_DIAGNOSIS_CANNOT_REPAIR_LIVE_TARGET', 403)
            checks = validate_checks(binding, target)
            if executor.live and not checks:
                raise IncidentError('REPAIR_SYMPTOM_CHECK_REQUIRED', 422)
            if payload['action'] == 'scale_service' and payload['parameters']['replicas'] > target.get('max_replicas', 1):
                raise IncidentError('REPAIR_PARAMETER_DENIED', 422)
            if payload['action'] == 'rollback_release' and payload['parameters']['version'] not in target.get('versions', []):
                raise IncidentError('REPAIR_PARAMETER_DENIED', 422)
            plan = self._plan(iid, payload, binding, target, executor, checks,
                              datetime.now(timezone.utc) + timedelta(minutes=15),
                              recommendation_source=recommendation_source, source_authorization=authorization)
            plans.append(plan)
            return plan
        return self._transaction(iid, principal, create)

    def list(self, iid, principal):
        incident = self.workflow.get_incident(iid, principal)
        plans = self.workflow._store.get_repairs(iid, principal)
        for plan in plans:
            plan['effective_status'] = plan['status']
            if plan['status'] in {'pending_approval', 'approved'}:
                if datetime.now(timezone.utc) >= datetime.fromisoformat(plan['expires_at']):
                    plan['effective_status'] = 'expired'
                elif (incident['revision'], incident['latest_run_id'], incident['business_status']) != (
                        plan['proposal']['revision'], plan['proposal']['run_id'],
                        'open' if 'rule_source' in plan else 'awaiting_confirmation'):
                    plan['effective_status'] = 'source_changed'
                else:
                    try:
                        if 'rule_source' in plan:
                            self._validate_target(incident, plan, principal)
                        else:
                            self._valid(incident, plan, principal)
                    except (IncidentError, ProviderError):
                        plan['effective_status'] = 'configuration_changed'
            for seq, event in enumerate(plan['events'], 1):
                event.setdefault('seq', seq)
        return plans

    def get(self, iid, pid, principal):
        return self._find(self.list(iid, principal), pid)

    @staticmethod
    def _find(plans, pid):
        plan = next((p for p in plans if p['id'] == pid), None)
        if plan is None:
            raise IncidentError('REPAIR_NOT_FOUND', 404)
        return plan

    def _valid(self, incident, plan, principal, *, rule=None):
        origin = plan.get('rule_source')
        if origin is None:
            run = self.workflow.get_run(plan['proposal']['run_id'], principal)
            authorization = plan.get('source_authorization')
            if self._eligible_engine(run, manual=bool(authorization)) != authorization:
                raise IncidentError('REPAIR_SOURCE_CHANGED')
        elif rule is None or origin['policy_digest'] != rule.fingerprint:
            raise IncidentError('RULE_AUTHORIZATION_REQUIRED', 403)
        self._current(incident, plan['proposal'])
        if datetime.now(timezone.utc) >= datetime.fromisoformat(plan['expires_at']):
            raise IncidentError('REPAIR_EXPIRED')
        return self._validate_target(incident, plan, principal)

    def _validate_target(self, incident, plan, principal):
        binding, target, executor = self._target(incident, principal, plan['proposal']['action'], plan['proposal']['target'])
        if binding.fingerprint != plan['binding_fingerprint'] or executor.name != plan['executor'] or executor.live != plan['live']:
            raise IncidentError('REPAIR_CONFIGURATION_CHANGED')
        if executor.live and not validate_checks(binding, target):
            raise IncidentError('REPAIR_SYMPTOM_CHECK_REQUIRED', 422)
        return binding, target, executor

    def approve(self, iid, pid, payload, principal):
        self._require_enabled()
        self._operator(principal)
        def change(incident, plans):
            plan = self._find(plans, pid)
            if payload['digest'] != plan['digest']:
                raise IncidentError('REPAIR_DIGEST_MISMATCH')
            desired = 'approved' if payload['decision'] == 'approve' else 'rejected'
            if plan['status'] == desired:
                return plan
            if plan['status'] != 'pending_approval':
                raise IncidentError('REPAIR_STATE_CONFLICT')
            guard_active(plans)
            if desired == 'approved':
                self._valid(incident, plan, principal)
            plan.update(status=desired, approved_by=principal.user_id)
            self._event(plan, desired)
            return plan
        return self._transaction(iid, principal, change)

    def execute(self, iid, pid, payload, principal, *, rule=None):
        self._require_enabled()
        self._operator(principal)
        if not self.capacity.acquire(blocking=False):
            raise IncidentError('REPAIR_CAPACITY_EXCEEDED', 429)
        try:
            return self._execute(iid, pid, payload, principal, rule=rule)
        finally:
            self.capacity.release()

    def _execute(self, iid, pid, payload, principal, *, rule=None):
        self._operator(principal)
        selected = {}
        def claim(incident, plans):
            plan = self._find(plans, pid)
            if ('rule_source' in plan) != (rule is not None):
                raise IncidentError('RULE_AUTHORIZATION_REQUIRED', 403)
            if 'execution_key' in plan:
                if plan['execution_key'] != payload['request_key']:
                    raise IncidentError('REPAIR_ALREADY_ATTEMPTED')
                return plan
            if plan['status'] != 'approved':
                raise IncidentError('REPAIR_APPROVAL_REQUIRED', 403)
            guard_active(plans)
            binding, target, executor = self._valid(incident, plan, principal, rule=rule)
            selected.update(binding=binding, target=target, executor=executor)
            plan.update(status='executing', execution_key=payload['request_key'])
            self._event(plan, 'execution_claimed')
            return plan
        plan = self._transaction(iid, principal, claim)
        if not selected:
            return plan  # Includes in-flight, interrupted and terminal calls; never replay a write.
        executor, target, proposal = selected['executor'], selected['target'], plan['proposal']
        deadline = time.monotonic() + 180
        status = 'blocked'
        baseline = None
        def checkpoint(kind, **fields):
            def save(incident, plans):
                stored = self._find(plans, pid)
                if stored['status'] != 'executing':
                    raise IncidentError('REPAIR_STATE_CONFLICT')
                if kind == 'action_started':
                    # Preflight may have waited on more than one upstream.
                    # Recheck authorization at the durable write boundary.
                    self._valid(incident, stored, principal, rule=rule)
                    if time.monotonic() >= deadline:
                        raise ProviderError('REPAIR_TIME_BUDGET_EXCEEDED')
                    if baseline is not None:
                        stamp = datetime.now(timezone.utc).timestamp()
                        for item in baseline['checks']:
                            if reason := stale_reason(item, stamp):
                                raise ProviderError(reason)
                self._event(stored, kind, **fields)
                return stored
            return self._transaction(iid, principal, save)
        attempted = False
        container = target.get('container_id')
        owns_container = False
        try:
            if container:
                with self.container_lock:
                    if container in self.active_containers:
                        raise ProviderError('TARGET_REPAIR_IN_PROGRESS')
                    self.active_containers.add(container)
                    owns_container = True
            before = executor.preflight(target, proposal['action'], proposal['parameters'])
            baseline = (self.symptom_verifier.verify(selected['binding'], target, deadline=deadline)
                        if target.get('symptom_checks') else None)
            if (executor.live or target.get('symptom_checks')) and not isinstance(baseline, dict):
                raise ProviderError('SYMPTOM_UNCONFIRMED')
            if baseline is not None and (baseline.get('state') != 'abnormal' or baseline.get('passed') is not False):
                checkpoint('preflight_blocked', observation=before, symptoms=baseline)
                if baseline.get('state') == 'healthy':
                    raise ProviderError('SYMPTOM_ALREADY_HEALTHY')
                raise ProviderError(baseline.get('code') or 'SYMPTOM_UNCONFIRMED')
            if rule is not None:
                if before.get('status') != 'exited':
                    raise ProviderError('RULE_TARGET_NOT_EXITED')
                checks = baseline['checks'] if baseline else []
                if any(check.get('code') for check in checks) or not any(
                        check['metric'] == 'workers_active' and check.get('value') == 0 for check in checks):
                    raise ProviderError('RULE_SYMPTOM_UNCONFIRMED')
            if time.monotonic() >= deadline:
                raise ProviderError('REPAIR_TIME_BUDGET_EXCEEDED')
            if datetime.now(timezone.utc) >= datetime.fromisoformat(plan['expires_at']):
                raise ProviderError('RULE_AUTHORIZATION_EXPIRED' if rule else 'REPAIR_EXPIRED')
            checkpoint('preflight_passed', observation=before, symptoms=baseline)
            operation = str(uuid4()) if getattr(executor, 'operation_id_required', False) else None
            if operation:
                before = {**before, 'operation_id':operation}
            checkpoint('action_started', operation_id=operation)
            attempted = True
            checked = getattr(executor, 'execute_checked', None)
            receipt = (checked(target, proposal['action'], proposal['parameters'], before) if callable(checked)
                       else executor.execute(target, proposal['action'], proposal['parameters']))
            operation = receipt.get('operation_id') if isinstance(receipt, dict) else None
            if operation:
                before = {**before, 'operation_id':operation}
            checkpoint('action_completed', operation_id=operation)
            status = 'manual_required'
            attempts, interval = target.get('verification_attempts', 3), target.get('verification_interval_seconds', 1)
            for attempt in range(attempts):
                if time.monotonic() >= deadline:
                    raise ProviderError('REPAIR_TIME_BUDGET_EXCEEDED')
                verification = executor.verify(target, proposal['action'], proposal['parameters'], before)
                symptoms = (self.symptom_verifier.verify(selected['binding'], target, deadline=deadline)
                            if verification.get('passed') is True and target.get('symptom_checks') else None)
                passed = verification.get('passed') is True and (symptoms is None and not executor.live
                                                                 or symptoms is not None and symptoms['passed'] is True)
                checkpoint('verification', attempt=attempt + 1, observation=verification,
                           symptoms=symptoms, passed=passed)
                if passed:
                    status = 'verified'
                    break
                if attempt < attempts - 1:
                    if time.monotonic() + interval >= deadline:
                        raise ProviderError('REPAIR_TIME_BUDGET_EXCEEDED')
                    time.sleep(interval)
        except Exception as exc:
            status = 'manual_required' if attempted else 'blocked'
            code = exc.code if isinstance(exc, (ProviderError, IncidentError)) else 'EXECUTOR_FAILED'
            checkpoint('execution_error', code=code)
        finally:
            if owns_container:
                with self.container_lock:
                    self.active_containers.remove(container)
        def finish(incident, plans):
            stored = self._find(plans, pid)
            if stored['status'] != 'executing':
                raise IncidentError('REPAIR_STATE_CONFLICT')
            stored['status'] = status
            self._event(stored, status)
            return stored
        return self._transaction(iid, principal, finish)

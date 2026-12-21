"""Exercise the worker rule path with mocked Docker and Prometheus."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
import httpx

from api.auth import Principal
from api.rule_path import router
from incidents.support import IncidentError
from providers.fixtures import ProviderError
from providers.registry import ServiceBinding, ServiceRegistry
from repairs.rule_path import AlertEvent, WorkerStartRule
from repairs.verification import SymptomVerifier
from storage.runs import MemoryRunStore
from tests.support import TestConfig
from workflow.dependencies import get_workflow_service
from workflow.service import WorkflowService


class WorkerExecutor:
    name = 'docker_lifecycle_cli'
    live = True
    actions = frozenset({'start_service'})
    verification = 'Check container and worker activity.'

    def __init__(self):
        self.writes = []
        self.state = 'exited'
        self.error = None

    def preflight(self, target, action, parameters):
        if self.state != 'exited':
            raise ProviderError('TARGET_NOT_STOPPED')
        return {'status': 'exited', 'running': False, 'paused': False, 'started_at': 'before'}

    def execute_checked(self, target, action, parameters, before):
        self.writes.append((target['container_id'], action, parameters))
        if self.error is not None:
            raise self.error
        return {'accepted': True}

    def verify(self, target, action, parameters, before):
        return {'passed': True, 'running': True, 'health': 'healthy'}


class WorkerRulePathTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, OPSPILOT_REPAIRS_ENABLED='1'))
        self.container_id = 'a' * 64
        self.executor = WorkerExecutor()
        self.store = MemoryRunStore()
        self.owner = Principal('platform', 'oncall', 'operator')
        self.model = Mock(side_effect=AssertionError('a rule must not call a model'))
        target = {'executor': self.executor.name, 'actions': ['start_service'], 'container_id': self.container_id,
                  'context': 'staging', 'verification_attempts': 1,
                  'symptom_checks': [{'metric': 'workers_active', 'operator': 'gte', 'threshold': 1}]}
        binding = ServiceBinding(self.owner.tenant_id, (self.owner.user_id,), 'enterprise-indexing', 'staging', 'v1',
            observations={'prometheus': {'url': 'http://127.0.0.1:9090'},
                          'metrics': {'workers_active': {'query': 'workers_active', 'freshness_query': 'worker_sample_age',
                                                         'unit': 'workers'}}}, repairs={'worker': target})
        self.workflow = WorkflowService('unused', config=TestConfig(), store=self.store,
            incident_model_factory=self.model, repair_executors={self.executor.name: self.executor},
            service_registry=ServiceRegistry([binding]), checkpoint_recovery=False)
        self.addCleanup(self.workflow.close)
        self.baseline = 0
        self.recovered = 1
        self.source_age = 5
        self.workflow.repairs.symptom_verifier = SymptomVerifier(transport=httpx.MockTransport(self.prometheus))
        now = datetime.now(timezone.utc)
        self.rule_values = {'tenant_id': self.owner.tenant_id, 'user_id': self.owner.user_id,
            'service': binding.service, 'service_version': binding.version, 'target': 'worker',
            'container_id': self.container_id, 'authorized_until': (now + timedelta(minutes=30)).isoformat(),
            'alert_labels': {'job': 'enterprise-knowledge-worker'}}
        self.alert_values = {'status': 'firing', 'fingerprint': 'a' * 16,
            'startsAt': (now - timedelta(seconds=30)).isoformat(),
            'labels': {'alertname': 'IndexingWorkerUnavailable', 'job': 'enterprise-knowledge-worker'}}

    def prometheus(self, request):
        query = request.url.params['query']
        if query == 'worker_sample_age':
            value = self.source_age
        else:
            self.assertEqual(query, 'workers_active')
            value = self.recovered if self.executor.writes else self.baseline
        samples = [] if value is None else [{'value': [float(request.url.params['time']), str(value)]}]
        return httpx.Response(200, json={'status': 'success', 'data': {'resultType': 'vector', 'result': samples}})

    def dispatch(self, *, rule=None, alert=None):
        rule = WorkerStartRule.model_validate({**self.rule_values, **(rule or {})})
        event = AlertEvent.model_validate({**self.alert_values, **(alert or {})})
        return self.workflow.repairs.dispatch_worker_alert(rule, event)

    def test_matching_alert_starts_worker_and_replays_same_operation_without_model(self):
        result = self.dispatch()
        self.assertEqual(result['status'], 'verified')
        equivalent_time = datetime.fromisoformat(self.alert_values['startsAt']).astimezone(timezone(timedelta(hours=8)))
        replay = self.dispatch(alert={'startsAt': equivalent_time.isoformat()})
        self.assertEqual(replay['status'], 'verified')
        self.assertEqual(replay['incident_id'], result['incident_id'])
        self.assertEqual(replay['plan_id'], result['plan_id'])
        self.assertEqual(self.executor.writes, [(self.container_id, 'start_service', {})])
        self.assertEqual(len(self.store.incidents), 1)
        incident = self.workflow.get_incident(result['incident_id'], self.owner)
        self.assertEqual((incident['environment'], incident['service']), ('staging', 'enterprise-indexing'))
        self.assertEqual(self.workflow.repairs.get(incident['id'], result['plan_id'], self.owner)['status'], 'verified')
        self.assertFalse(self.store.runs)
        self.model.assert_not_called()

    def test_uncertain_or_healthy_baseline_blocks_before_write(self):
        for index, (value, age) in enumerate(((None, 5), (0, 300), (2, 5))):
            with self.subTest(value=value, age=age):
                self.baseline, self.source_age = value, age
                result = self.dispatch(alert={'fingerprint': f'{index:016x}'})
                self.assertEqual(result['status'], 'blocked')
                self.assertFalse(self.executor.writes)
        self.model.assert_not_called()

    def test_existing_running_container_blocks_before_write(self):
        self.executor.state = 'running'
        self.assertEqual(self.dispatch()['status'], 'blocked')
        self.assertFalse(self.executor.writes)

    def test_pending_rule_plan_cannot_be_executed_by_regular_repair_endpoint(self):
        repairs = self.workflow.repairs
        with patch.object(repairs, 'execute', side_effect=IncidentError('REPAIR_CAPACITY_EXCEEDED', 429)):
            with self.assertRaises(IncidentError):
                self.dispatch()
        incident = self.workflow.list_incidents(self.owner)[0]
        plan = repairs.list(incident['id'], self.owner)[0]
        self.assertEqual(plan['effective_status'], 'approved')
        with self.assertRaises(IncidentError) as error:
            repairs.execute(incident['id'], plan['id'], {'request_key': incident['id']}, self.owner)
        self.assertEqual(error.exception.code, 'RULE_AUTHORIZATION_REQUIRED')
        self.assertFalse(self.executor.writes)
        self.assertEqual(self.dispatch()['status'], 'verified')
        self.assertEqual(len(self.executor.writes), 1)

    def test_failed_recovery_stays_manual_on_redelivery(self):
        self.recovered = 0
        result = self.dispatch()
        self.assertEqual(result['status'], 'manual_required')
        self.assertEqual(self.dispatch()['plan_id'], result['plan_id'])
        self.assertEqual(len(self.executor.writes), 1)
        self.model.assert_not_called()

    def test_unknown_execution_receipt_stays_manual_on_redelivery(self):
        self.executor.error = ProviderError('TIMEOUT', retryable=True)
        result = self.dispatch()
        self.assertEqual(result['status'], 'manual_required')
        self.assertEqual(self.dispatch()['plan_id'], result['plan_id'])
        next_alert = self.dispatch(alert={'fingerprint': 'b' * 16})
        self.assertEqual(next_alert['status'], 'blocked')
        self.assertEqual(next_alert['code'], 'RULE_PREVIOUS_ATTEMPT_REQUIRES_REVIEW')
        self.assertEqual(len(self.executor.writes), 1)
        self.assertEqual(len(self.store.incidents), 1)

    def test_outside_rule_and_recovered_notifications_do_not_create_incidents(self):
        labels = {**self.alert_values['labels'], 'job': 'another-worker'}
        self.assertEqual(self.dispatch(alert={'labels': labels})['status'], 'unmatched')
        production = {**self.alert_values['labels'], 'environment': 'production'}
        self.assertEqual(self.dispatch(alert={'labels': production})['status'], 'unmatched')
        self.assertEqual(self.dispatch(alert={'status': 'resolved'})['status'], 'resolved')
        self.assertFalse(self.store.incidents)
        self.assertFalse(self.executor.writes)

    def test_stale_notification_cannot_create_an_operation(self):
        stale = datetime.now(timezone.utc) - timedelta(minutes=15)
        self.assertEqual(self.dispatch(alert={'startsAt': stale.isoformat()})['status'], 'stale')
        self.assertFalse(self.store.incidents)
        self.assertFalse(self.executor.writes)

    def test_disabled_blocks_configured_worker_rule_before_creating_incident(self):
        del os.environ['OPSPILOT_REPAIRS_ENABLED']
        os.environ.update(INCIDENT_WORKER_RULE=json.dumps(self.rule_values), INCIDENT_WORKER_RULE_TOKEN='fixture')
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_workflow_service] = lambda: self.workflow

        async def submit():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                return await client.post('/api/v1/rule-path/alertmanager', json={'alerts': [self.alert_values]},
                                         headers={'Authorization': 'Bearer fixture'})

        response = asyncio.run(submit())
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()['detail'], 'WORKER_RULE_DISABLED')
        with self.assertRaisesRegex(IncidentError, 'REPAIRS_DISABLED'):
            self.dispatch()
        self.assertFalse(self.store.incidents)
        self.assertFalse(self.executor.writes)
        self.model.assert_not_called()

    def test_alertmanager_webhook_requires_dedicated_token(self):
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_workflow_service] = lambda: self.workflow
        token = 'fixture-only-worker-ingress-token'
        payload = {'version': '4', 'status': 'firing', 'alerts': [{**self.alert_values,
            'annotations': {'description': 'Fixture alert'}, 'generatorURL': 'http://test.invalid'}]}

        async def submit():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                path = '/api/v1/rule-path/alertmanager'
                response = await client.post(path, json=payload, headers={'Authorization': 'Bearer wrong-token'})
                self.assertEqual(response.status_code, 401)
                self.assertFalse(self.executor.writes)
                response = await client.post(path, json=payload, headers={'Authorization': f'Bearer {token}'})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()['items'][0]['status'], 'verified')

        with patch.dict(os.environ, {'INCIDENT_WORKER_RULE': json.dumps(self.rule_values), 'INCIDENT_WORKER_RULE_TOKEN': token}):
            asyncio.run(submit())
        self.assertEqual(len(self.executor.writes), 1)

"""Real API/graph/repair wiring with fixed model and HTTP responses; no paid calls."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx

from api.auth import Principal, get_current_principal, router as auth_router
from api.incidents import router as incidents_router
from api.repairs import router as repairs_router
from config.incident import IncidentConfig
from providers.observations import HTTPObservationProvider
from providers.registry import ServiceBinding, ServiceRegistry
from repairs.application import ApplicationHTTPExecutor
from repairs.source import assess_manual_source, authorize_manual_source
from repairs.verification import SymptomVerifier
from storage.runs import MemoryRunStore
from workflow.dependencies import get_workflow_service
from workflow.service import WorkflowService
from agents.simulation import scripted_model


class V2ManualRepairTests(unittest.TestCase):
    def make_store(self):
        return MemoryRunStore()

    def setUp(self):
        self.enterContext(patch.dict(os.environ, OPSPILOT_REPAIRS_ENABLED='1'))
        self.owner = Principal('repair_v2_' + uuid4().hex, 'alice', 'operator')
        self.principal = self.owner
        self.writes, self.fail_receipt = 0, False
        self.state = {'target_id': 'worker', 'scope': 'repair-test', 'kind': 'consumer',
            'revision': 1, 'healthy': False, 'supported_actions': ['resume_consumer'],
            'consumer_paused': True, 'resume_allowed': True}
        self.transport = httpx.MockTransport(self.platform)
        self.binding = ServiceBinding(self.owner.tenant_id, ('alice',), 'repair-worker', 'staging', 'v1',
            observations={'prometheus': {'url': 'https://repair-test.invalid'},
                'metrics': {'queue_depth': {'query': 'registered_queue_depth', 'unit': 'items',
                    'freshness_query': 'registered_queue_age'}}},
            repairs={'worker': {'executor': 'application_http', 'url': 'https://repair-test.invalid',
                'control_target': 'worker', 'control_scope': 'repair-test',
                'actions': ['resume_consumer'], 'verification_attempts': 1,
                'symptom_checks': [{'metric': 'queue_depth', 'operator': 'lte', 'threshold': 0}]}})
        self.store = self.make_store()
        self.service = WorkflowService('unused', store=self.store,
            config=IncidentConfig(api_key='fixed-response-control', model='control-model'),
            service_registry=self.registry(self.binding),
            incident_model_factory=lambda *_: scripted_model(None),
            repair_executors={'application_http': ApplicationHTTPExecutor(transport=self.transport)},
            checkpoint_recovery=False)
        self.service.repairs.symptom_verifier = SymptomVerifier(transport=self.transport)
        app = FastAPI()
        app.include_router(auth_router)
        app.include_router(incidents_router)
        app.include_router(repairs_router)
        app.dependency_overrides[get_workflow_service] = lambda: self.service
        app.dependency_overrides[get_current_principal] = lambda: self.principal
        self.client = TestClient(app)
        end = datetime.now(timezone.utc)
        fields = {'title': 'Paused consumer', 'symptoms': 'Work is waiting', 'service': 'repair-worker',
            'environment': 'staging', 'service_version': 'v1', 'start': (end-timedelta(minutes=2)).isoformat(),
            'end': end.isoformat(), 'occurred_at': end.isoformat(), 'purpose': 'diagnosis'}
        response = self.client.post('/api/v1/incidents', json=fields)
        self.assertEqual(response.status_code, 201, response.text)
        self.incident = response.json()
        self.route = f'/api/v1/incidents/{self.incident["id"]}/repairs'

    def registry(self, binding):
        return ServiceRegistry([binding], provider_factory=lambda b,t,p:
            HTTPObservationProvider(b,t,p,transport=self.transport))

    def platform(self, request):
        path = request.url.path
        if path == '/api/v1/query_range':
            return httpx.Response(200, json={'status': 'success', 'data': {'resultType': 'matrix',
                'result': [{'values': [[float(request.url.params['end']), '10']]}]}})
        if path == '/api/v1/query':
            value = 0 if request.url.params['query'] == 'registered_queue_age' or self.writes else 10
            return httpx.Response(200, json={'status': 'success', 'data': {'resultType': 'vector',
                'result': [{'value': [datetime.now(timezone.utc).timestamp(), str(value)]}]}})
        if path == '/ops/targets/worker' and request.method == 'GET':
            return httpx.Response(200, json=self.state)
        if path == '/ops/targets/worker/actions/resume_consumer' and request.method == 'POST':
            body = json.loads(request.content)
            self.assertEqual(body['expected_revision'], self.state['revision'])
            self.writes += 1
            self.state.update(revision=2, healthy=True, consumer_paused=False,
                              last_operation_id=body['operation_id'])
            return httpx.Response(200, json={'accepted': not self.fail_receipt,
                'operation_id': body['operation_id'], 'target_id': 'worker', 'scope': 'repair-test'})
        raise AssertionError(f'Unexpected external request: {request.method} {path}')

    def tearDown(self):
        self.client.close()
        self.service.close()

    def diagnose(self, *, repairs_enabled=True):
        response = self.client.post(f'/api/v1/incidents/{self.incident["id"]}/diagnoses', json={
            'request_key': 'diagnose', 'execution_mode': 'live', 'model_budget': 8, 'tool_budget': 4})
        self.assertEqual(response.status_code, 202, response.text)
        self.run_id = response.json()['run_id']
        result = asyncio.run(self.service.wait_result(self.run_id, self.owner))
        self.assertEqual(result['status'], 'completed', result.get('run_summary'))
        self.assertIs(result['manual_repair']['eligible'], repairs_enabled, result['manual_repair'])
        self.assertFalse(result['repair_eligible'])  # Model recommendations stay read-only.
        self.assertEqual(self.writes, 0)
        self.incident = self.service.get_incident(self.incident['id'], self.owner)
        if not repairs_enabled:
            return result
        self.payload = {'request_key': 'manual-plan', 'revision': self.incident['revision'], 'run_id': self.run_id,
            'action': 'resume_consumer', 'target': 'worker', 'parameters': {},
            'reason': 'Operator independently checked the pause condition.',
            'evidence_ids': result['manual_repair']['mechanism_evidence_ids'][:1],
            'approval_details': {'condition': 'Pause reason has been removed.',
                'risk': 'Queued work will resume.', 'expected_result': 'Fresh queue depth returns to zero.'}}
        return result

    def propose(self):
        response = self.client.post(self.route, json=self.payload)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def approve(self, plan):
        response = self.client.post(f'{self.route}/{plan["id"]}/approval',
                                   json={'digest': plan['digest'], 'decision': 'approve'})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def execute(self, plan, key='execute'):
        return self.client.post(f'{self.route}/{plan["id"]}/execute', json={'request_key': key})

    def test_default_off_keeps_recommendations_and_manual_resolution(self):
        del os.environ['OPSPILOT_REPAIRS_ENABLED']
        self.assertIs(self.client.get('/api/v1/auth/me').json()['repairs_enabled'], False)
        self.assertEqual(self.client.get('/api/v1/repair-actions').json()['items'], [])
        base = f'/api/v1/incidents/{self.incident["id"]}'
        self.assertEqual(self.client.get(base + '/repair-capabilities').json()['items'], [])
        self.assertEqual(self.service.repairs.capabilities(self.binding), [])
        result = self.diagnose(repairs_enabled=False)
        self.assertTrue(result['output']['recommended_actions'])
        with patch.dict(os.environ, OPSPILOT_REPAIRS_ENABLED='1'):
            from repairs.source import authorize_manual_source
            self.assertIsNone(authorize_manual_source(self.store.get(self.run_id, self.owner)))
        self.assertEqual(self.incident['business_status'], 'awaiting_confirmation')
        resolution = {'request_key': 'manual-review', 'revision': self.incident['revision'],
                      'run_id': self.run_id, 'confirmed_cause': 'Consumer paused',
                      'resolution': 'Operator resumed it and verified normal processing.'}
        response = self.client.post(base + '/resolution', json=resolution)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['business_status'], 'resolved')
        self.assertEqual(self.client.get(self.route).json()['items'], [])
        self.assertEqual(self.writes, 0)

    def test_disabled_blocks_all_mutations_including_an_approved_plan(self):
        self.assertIs(self.client.get('/api/v1/auth/me').json()['repairs_enabled'], True)
        self.assertTrue(self.client.get('/api/v1/repair-actions').json()['items'])
        self.diagnose()
        plan = self.approve(self.propose())
        route = f'{self.route}/{plan["id"]}'
        before = self.client.get(route).json()
        for value in ('0', '', 'invalid'):
            os.environ['OPSPILOT_REPAIRS_ENABLED'] = value
            self.assertIs(self.client.get('/api/v1/auth/me').json()['repairs_enabled'], False)
            for url, body in [
                (self.route, self.payload),
                (self.route + '/from-recommendation', {'request_key': 'convert', 'action_index': 0,
                    'revision': self.incident['revision'], 'run_id': self.run_id}),
                (route + '/approval', {'decision': 'approve', 'digest': plan['digest']}),
                (route + '/execute', {'request_key': 'cannot-execute'}),
            ]:
                response = self.client.post(url, json=body)
                self.assertEqual(response.status_code, 403, response.text)
                self.assertEqual(response.json()['detail'], 'REPAIRS_DISABLED')
            self.assertEqual(self.client.get(route).json(), before)
            self.assertEqual(self.client.get(route + '/events').json()['items'], before['events'])
        self.assertEqual(self.writes, 0)

    def test_api_diagnosis_manual_approval_execution_verification_and_replay(self):
        result = self.diagnose()
        plan = self.propose()
        self.assertEqual(self.propose()['id'], plan['id'])
        self.assertEqual(plan['source_authorization'], result['manual_repair'])
        self.assertEqual(self.execute(plan).status_code, 403)
        self.assertEqual(self.writes, 0)
        self.approve(plan)
        response = self.execute(plan)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['status'], 'verified', response.text)
        self.assertEqual(self.execute(plan).json()['status'], 'verified')
        self.assertEqual(self.execute(plan, 'different').status_code, 409)
        self.assertEqual(self.writes, 1)
        self.assertEqual(self.store.get(self.run_id)['result'], result)
        self.assertEqual(self.service.get_incident(self.incident['id'], self.owner)['business_status'],
                         'awaiting_confirmation')

    def test_unknown_or_healthy_baseline_never_writes(self):
        self.diagnose()
        stamp = datetime.now(timezone.utc).timestamp()
        value = {'value': [stamp, '10']}
        initial = deepcopy(self.state)
        for index, (samples, age, code) in enumerate([
            ([], 0, 'SYMPTOM_SAMPLE_MISSING'),
            ([{'value': [stamp, 'NaN']}], 0, 'SYMPTOM_RESPONSE_INVALID'),
            ([{'value': [stamp, True]}], 0, 'SYMPTOM_RESPONSE_INVALID'),
            ([{'value': {str(stamp): 'invalid', '10': 'invalid'}}], 0, 'SYMPTOM_RESPONSE_INVALID'),
            ([value], False, 'SYMPTOM_FRESHNESS_INVALID'),
            ([value, value], 0, 'SYMPTOM_NOT_AGGREGATED'),
            ([{'value': [stamp-3600, '10']}], 0, 'SYMPTOM_SAMPLE_STALE'),
            ([value], 3600, 'SYMPTOM_SOURCE_STALE'),
            (None, 0, 'PROVIDER_HTTP_ERROR'),
            ([{'value': [stamp, '0']}], 0, 'SYMPTOM_ALREADY_HEALTHY'),
        ]):
            with self.subTest(code=code):
                self.writes, self.state = 0, deepcopy(initial)
                def metrics(request):
                    if samples is None:
                        return httpx.Response(503)
                    result = ([{'value': [stamp, str(age)]}]
                              if request.url.params['query'] == 'registered_queue_age' else samples)
                    return httpx.Response(200, json={'status': 'success',
                        'data': {'resultType': 'vector', 'result': result}})
                self.service.repairs.symptom_verifier = SymptomVerifier(transport=httpx.MockTransport(metrics))
                self.payload['request_key'] = f'plan-{index}'
                plan = self.approve(self.propose())
                result = self.execute(plan).json()
                self.assertEqual(self.writes, 0)
                self.assertEqual(result['status'], 'blocked')
                self.assertIn(code, [e.get('code') for e in result['events']])
                self.assertNotIn('action_started', [e['type'] for e in result['events']])

    def test_one_abnormal_and_one_unknown_check_blocks_repair(self):
        self.binding.observations['metrics']['second'] = {
            'query': 'missing', 'freshness_query': 'age', 'unit': 'items'}
        self.binding.repairs['worker']['symptom_checks'].append(
            {'metric': 'second', 'operator': 'lte', 'threshold': 0})
        self.service.services = self.registry(self.binding)
        self.diagnose()
        plan = self.approve(self.propose())
        def metrics(request):
            if request.url.params['query'] == 'missing':
                return httpx.Response(200, json={'status': 'success',
                    'data': {'resultType': 'vector', 'result': []}})
            return self.platform(request)
        self.service.repairs.symptom_verifier = SymptomVerifier(transport=httpx.MockTransport(metrics))
        result = self.execute(plan).json()
        self.assertEqual(self.writes, 0)
        self.assertEqual(result['status'], 'blocked')
        self.assertIn('SYMPTOM_SAMPLE_MISSING', [e.get('code') for e in result['events']])

    def test_source_assessment_rejects_stale_reviews_and_unverified_or_incomplete_sources(self):
        result = self.diagnose()
        mutations = [lambda r:r.update(status='partial'), lambda r:r.update(review_status='not_performed'),
            lambda r:r.update(execution_mode='scripted_control_only'), lambda r:r.update(purpose='status_check'),
            lambda r:r['item_reviews'][0].update(target_version='stale'),
            lambda r:r['reviews'][-1]['review'].update(evidence_pack_version='stale'),
            lambda r:r['drafts'][-1]['draft']['claims'][0].update(statement='Changed after review'),
            lambda r:r['evidence'][0]['payload'].update(source_type='user_submission'),
            lambda r:r.update(followup={'submissions':[{'observations':[{'content':'unverified'}]}]}),
            lambda r:r.update(source_basis={'user_observations':1}),
            lambda r:r['run_outcome']['investigation']['blockers'].append('SOURCE_TRUNCATED'),
            lambda r:r.update(drafts=[]), lambda r:r.update(item_reviews=[])]
        for index, mutate in enumerate(mutations):
            changed = deepcopy(result)
            mutate(changed)
            self.assertFalse(assess_manual_source(changed)['eligible'], index)

    def test_historical_report_and_model_recommendations_cannot_bypass_manual_gate(self):
        self.diagnose()
        wrong_run = self.store.get(self.run_id)
        wrong_run['run_id'] = 'another-run'
        self.assertIsNone(authorize_manual_source(wrong_run))
        response = self.client.post(self.route+'/from-recommendation', json={
            'request_key':'auto', 'revision':self.incident['revision'], 'run_id':self.run_id, 'action_index':0})
        self.assertEqual(response.json()['detail'], 'REPAIR_ENGINE_NOT_ELIGIBLE')
        self.store.runs[self.run_id]['result'].pop('manual_repair')
        response = self.client.post(self.route, json=self.payload)
        self.assertEqual(response.json()['detail'], 'REPAIR_ENGINE_NOT_ELIGIBLE')
        self.assertEqual(self.writes, 0)

    def test_operator_approval_details_digest_and_scope_are_required(self):
        self.diagnose()
        response = self.client.post(self.route, json={**self.payload, 'approval_details':None})
        self.assertEqual(response.json()['detail'], 'REPAIR_RECOMMENDATION_INCOMPLETE')
        response = self.client.post(self.route, json={**self.payload, 'evidence_ids':['unrelated']})
        self.assertEqual(response.json()['detail'], 'REPAIR_EVIDENCE_INVALID')
        plan = self.propose()
        self.principal = Principal(self.owner.tenant_id, 'alice', 'reader')
        response = self.client.post(f'{self.route}/{plan["id"]}/approval', json={'digest':plan['digest'],'decision':'approve'})
        self.assertEqual(response.status_code, 403)
        self.principal = self.owner
        response = self.client.post(f'{self.route}/{plan["id"]}/approval', json={'digest':'0'*64,'decision':'approve'})
        self.assertEqual(response.json()['detail'], 'REPAIR_DIGEST_MISMATCH')
        self.assertEqual(self.writes, 0)

    def test_binding_change_between_diagnosis_and_proposal_is_denied(self):
        self.diagnose()
        changed = deepcopy(self.binding)
        changed.repairs['worker']['verification_attempts'] = 2
        self.service.services = self.registry(changed)
        response = self.client.post(self.route, json=self.payload)
        self.assertEqual(response.json()['detail'], 'REPAIR_CONFIGURATION_CHANGED')
        self.assertEqual(self.writes, 0)

    def test_source_changed_after_approval_prevents_write(self):
        self.diagnose()
        plan = self.approve(self.propose())
        self.store.runs[self.run_id]['result']['item_reviews'][0]['target_version'] = 'stale'
        response = self.execute(plan)
        self.assertEqual(response.json()['detail'], 'REPAIR_ENGINE_NOT_ELIGIBLE')
        self.assertEqual(self.writes, 0)

    def test_configuration_change_after_approval_prevents_write(self):
        self.diagnose()
        plan = self.approve(self.propose())
        changed = deepcopy(self.binding)
        changed.repairs['worker']['verification_attempts'] = 2
        self.service.services = self.registry(changed)
        response = self.execute(plan)
        self.assertEqual(response.json()['detail'], 'REPAIR_CONFIGURATION_CHANGED')
        self.assertEqual(self.writes, 0)

    def test_registration_change_during_preflight_blocks_execution(self):
        self.diagnose()
        plan = self.approve(self.propose())
        changed = deepcopy(self.binding)
        changed.repairs['worker']['verification_attempts'] = 2

        def metrics(request):
            result = self.platform(request)
            if request.url.params['query'] == 'registered_queue_age':
                self.service.services = self.registry(changed)
            return result

        self.service.repairs.symptom_verifier = SymptomVerifier(transport=httpx.MockTransport(metrics))
        result = self.execute(plan).json()
        self.assertEqual(self.writes, 0)
        self.assertEqual(result['status'], 'blocked')
        self.assertIn('REPAIR_CONFIGURATION_CHANGED', [e.get('code') for e in result['events']])
        self.assertNotIn('action_started', [e['type'] for e in result['events']])

    def test_incident_revision_change_invalidates_approved_plan(self):
        self.diagnose()
        plan = self.approve(self.propose())
        self.store.incidents[self.incident['id']]['revision'] += 1
        response = self.execute(plan)
        self.assertEqual(response.json()['detail'], 'REPAIR_SOURCE_CHANGED')
        self.assertEqual(self.writes, 0)

    def test_other_user_cannot_read_or_execute_plan(self):
        self.diagnose()
        plan = self.approve(self.propose())
        self.principal = Principal(self.owner.tenant_id, 'bob', 'operator')
        self.assertEqual(self.client.get(self.route).status_code, 404)
        self.assertEqual(self.execute(plan).status_code, 404)
        self.assertEqual(self.writes, 0)

    def test_unknown_write_receipt_is_not_automatically_repeated(self):
        self.diagnose()
        plan = self.approve(self.propose())
        self.fail_receipt = True
        response = self.execute(plan)
        self.assertEqual(response.json()['status'], 'manual_required', response.text)
        self.assertEqual(self.execute(plan).json()['status'], 'manual_required')
        self.assertEqual(self.writes, 1)

    def test_concurrent_execution_claims_only_one_external_write(self):
        self.diagnose()
        plan = self.approve(self.propose())
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: self.service.repairs.execute(self.incident['id'], plan['id'],
                                      {'request_key':'same'}, self.owner), range(2)))
        self.assertIn('verified', [r['status'] for r in results])
        self.assertEqual(self.writes, 1)

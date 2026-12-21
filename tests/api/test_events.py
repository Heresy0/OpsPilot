"""共享契约、身份隔离、版本冲突、重放和上游故障。"""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from api.auth import Principal, get_current_principal
from app_main import create_app
from incidents.support import IncidentError
from providers.events import seal_for_resolution
from providers.fixtures import ProviderError
from providers.registry import ServiceBinding, ServiceRegistry
from workflow.dependencies import get_workflow_service

SAMPLES = json.loads((Path(__file__).resolve().parents[2] / 'fixtures/v12/contracts.json').read_text(encoding='utf-8'))
DETAIL = SAMPLES['detail']
EVENT = DETAIL['event_id']
PATH = '/api/v1/events'
SCOPE = '?service=indexing&environment=staging'
ROUTE = dict(tenant_id='team', owner='oncall', service='indexing', environment='staging',
             version='v1', source='local', rules=DETAIL['policy_snapshot']['rules'])
SOURCE = dict(owner='oncall', source='local', url='http://127.0.0.1:1', authorization_env='READ', retry_env='WRITE')


class EventTests(unittest.TestCase):
    def setUp(self):
        self.actor = Principal('team', 'oncall', 'operator')
        registry = ServiceRegistry([ServiceBinding(tenant_id='team', service='indexing', environment='staging',
            version='v1', users=('oncall', 'other'), observations={'alerts': SOURCE})])
        self.link = dict(source='local', **{k: DETAIL[k] for k in ('service', 'environment', 'service_version',
            'event_id', 'event_revision', 'ticket_reason', 'incident_id', 'business_status')})
        self.workflow = SimpleNamespace(services=registry, bridge_routes=(('BRIDGE', ROUTE),),
            event_statuses=Mock(return_value={DETAIL['incident_id']: self.link}))
        app = create_app()
        app.dependency_overrides[get_workflow_service] = lambda: self.workflow
        app.dependency_overrides[get_current_principal] = lambda: self.actor
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.control = self.enterContext(patch('providers.events.request_json'))

    def test_shared_samples_pagination_and_scope(self):
        for suffix, sample in [('', 'events'), ('/' + EVENT, 'detail'), ('/' + EVENT + '/alerts', 'members'),
                               ('/' + EVENT + '/timeline', 'timeline')]:
            self.control.return_value = SAMPLES[sample]
            response = self.client.get(PATH + suffix + SCOPE)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers['cache-control'], 'no-store')
            self.assertEqual(self.control.call_args.kwargs['bearer_env'], 'READ')
            self.assertEqual(self.control.call_args.kwargs['params'],
                             dict(source='local', service='indexing', environment='staging'))
            if sample == 'members':
                self.assertEqual(response.json()['items'][0]['starts_at'], SAMPLES['members']['items'][0]['starts_at'])
            if sample == 'detail':
                self.assertEqual(response.json()['business_status'], 'open')
                self.assertEqual(response.json()['event_id'], EVENT)
        self.control.return_value = dict(items=[SAMPLES['unconfirmed']], next=None)
        data = self.client.get(PATH + SCOPE + '&status=firing&after=' + EVENT).json()
        self.assertEqual(self.control.call_args.kwargs['params']['after'], EVENT)
        self.assertIsNone(data['items'][0]['incident_id'])
        self.assertIsNone(data['items'][0]['business_status'])

    def test_foreign_identity_and_query_parameters(self):
        for invalid in ['/bad' + SCOPE, SCOPE + '&source=foreign', SCOPE + '&tenant_id=bad',
                        SCOPE + '&service=other', SCOPE + '&after=bad', SCOPE + '&start=2026-12-01']:
            self.assertEqual(self.client.get(PATH + invalid).status_code, 422)
        for actor in [Principal('team', 'oncall'), Principal('team', 'other', 'operator'),
                      Principal('another', 'oncall', 'operator')]:
            self.actor = actor
            self.assertIn(self.client.get(PATH + '/' + EVENT + SCOPE).status_code, (403, 404))
            self.assertIn(self.client.post(PATH + '/' + EVENT + '/ticket' + SCOPE, json={
                'reason': '复盘', 'request_key': 'key', 'expected_revision': 2}).status_code, (403, 404))
        self.control.assert_not_called()

    def test_inconsistent_payloads_and_unknown_receipt(self):
        path = PATH + '/' + EVENT + SCOPE
        for bad in [dict(event_id=str(uuid4())), dict(service='other'), dict(dispatch='pending'),
                    dict(active_count=2), dict(ticket_reason=None), dict(job_id=str(uuid4())),
                    dict(policy_revision=7), dict(authorization_env='secret')]:
            self.control.return_value = dict(DETAIL, **bad)
            self.assertEqual(self.client.get(path).status_code, 502)
        self.control.return_value = DETAIL
        self.link['source'] = 'foreign'
        self.assertEqual(self.client.get(path).status_code, 502)
        self.control.return_value = dict(items=[dict(SAMPLES['members']['items'][0], event_id=str(uuid4()))], next=None)
        self.assertEqual(self.client.get(PATH + '/' + EVENT + '/alerts' + SCOPE).status_code, 502)
        for code, status in [('EVENT_NOT_FOUND', 404), ('TIMEOUT', 503), ('EVENT_SCOPE_DENIED', 403)]:
            self.control.side_effect = ProviderError(code)
            self.assertEqual(self.client.get(path).status_code, status)

    def test_action_identity_input_replay_and_conflict(self):
        path = PATH + '/' + EVENT + '/ticket' + SCOPE
        body = dict(reason='复盘', expected_revision=1, request_key='key')
        for bad in [dict(actor='other'), dict(endpoint='url'), dict(reason='  '), dict(request_key=''),
                    dict(expected_revision=True), dict(misgrouped=True)]:
            self.assertEqual(self.client.post(path, json=dict(body, **bad)).status_code, 422)
        self.control.assert_not_called()
        result = dict(event_id=EVENT, job_id=DETAIL['incident_id'], created=True, replayed=False, revision=2)
        self.control.return_value = result
        response = self.client.post(path, json=body)
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(self.control.call_args.kwargs['bearer_env'], 'WRITE')
        self.assertEqual(self.control.call_args.kwargs['json_body'], dict(body, actor='oncall'))
        self.control.return_value = dict(result, created=False, replayed=True)
        self.assertTrue(self.client.post(path, json=body).json()['replayed'])
        self.control.side_effect = ProviderError('EVENT_REVISION_CONFLICT')
        res = self.client.post(path.replace('/ticket', '/seal'), json=dict(body, misgrouped=True))
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json(), {'detail': 'EVENT_REVISION_CONFLICT'})

    def test_resolution_must_seal_the_correct_event_or_fail(self):
        current = dict(DETAIL, sealed_at=None, seal_reason=None, resolved_at=None, status='firing', active_count=1)
        self.control.side_effect = [current, ProviderError('TIMEOUT')]
        with self.assertRaisesRegex(IncidentError, 'EVENT_UPSTREAM_UNAVAILABLE'):
            seal_for_resolution(self.workflow, self.actor, self.link, 'resolve')
        self.assertEqual(self.control.call_args.kwargs['json_body']['expected_revision'], current['revision'])
        self.control.side_effect = [DETAIL]
        seal_for_resolution(self.workflow, self.actor, self.link, 'resolve')
        self.assertEqual(self.control.call_count, 3)
        self.control.side_effect = [current]
        with self.assertRaisesRegex(IncidentError, 'EVENT_LINK_MISMATCH'):
            seal_for_resolution(self.workflow, self.actor, dict(self.link, incident_id=str(uuid4())), 'resolve')
        self.assertEqual(self.control.call_count, 4)

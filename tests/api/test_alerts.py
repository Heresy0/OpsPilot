import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from api.auth import Principal, get_current_principal
from app_main import create_app
from providers.configuration import validate_configuration
from providers.fixtures import ProviderError
from providers.registry import ServiceBinding, ServiceRegistry
from workflow.dependencies import get_workflow_service


SOURCE = {'owner': 'oncall', 'source': 'local-receiver',
          'url': 'http://127.0.0.1:18091', 'authorization_env': 'LOCAL_ALERT_READ_TOKEN'}
SERVICE = {'tenant_id': 'local-team', 'service': 'worker', 'environment': 'staging',
           'version': 'v2', 'users': ['oncall', 'colleague'], 'observations': {'alerts': SOURCE}}
PATH = '/api/v1/alerts?service=worker&environment=staging'
HOT = PATH.replace('/alerts?', '/alert-hotspots?')
ROUTE = dict(tenant_id='local-team', owner='oncall', source=SOURCE['source'], service='worker',
             environment='staging', version='v2', rules=['WorkerUnavailable', 'Other'])


class AlertTests(unittest.TestCase):
    def setUp(self):
        self.owner = Principal('local-team', 'oncall', 'operator')
        self.registry = ServiceRegistry([ServiceBinding(**SERVICE)])
        self.app = create_app()
        self.app.dependency_overrides[get_workflow_service] = lambda: SimpleNamespace(
            services=self.registry, bridge_routes=(('BRIDGE_TOKEN', ROUTE),))
        self.app.dependency_overrides[get_current_principal] = lambda: self.owner
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

    @patch('api.alerts.request_json')
    def test_filters_metadata_and_completed_link(self, read):
        cursor = str(uuid4())
        row = {'id': str(uuid4()), 'fingerprint': 'abc123', 'name': 'WorkerUnavailable',
               'severity': 'high', 'status': 'resolved', 'version': 'v1',
               'starts_at': '2026-12-12T00:00:00Z', 'ends_at': '2026-12-12T00:02:00Z',
               'received_at': '2026-12-12T00:01:00Z', 'dispatch': 'completed',
               'attempts': 2, 'incident_id': str(uuid4()), 'last_error': None}
        read.return_value = {'items': [{**row, 'lease_token': 'private'}], 'next': None}
        response = self.client.get(PATH + '&status=resolved&dispatch=completed&after=' + cursor)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['items'], [row])
        self.assertEqual(response.headers['cache-control'], 'no-store')
        read.assert_called_once_with(SOURCE['url'], 'GET', '/internal/v1/alerts',
            params={'service': 'worker', 'environment': 'staging', 'source': SOURCE['source'],
                    'status': 'resolved', 'dispatch': 'completed', 'after': cursor},
            bearer_env=SOURCE['authorization_env'])
        catalog = self.client.get('/api/v1/incident-services')
        self.assertTrue(catalog.json()['items'][0]['alerts_enabled'])
        self.assertNotIn(SOURCE['authorization_env'], catalog.text)
        self.assertNotIn(SOURCE['url'], catalog.text)
        for invalid in [{'dispatch': 'failed'}, {'incident_id': None}, {'ends_at': None},
                        {'last_error': 'private upstream message'}]:
            with self.subTest(invalid=invalid):
                read.return_value = {'items': [{**row, **invalid}], 'next': None}
                rejected = self.client.get(PATH)
                self.assertEqual(rejected.status_code, 502)
                self.assertNotIn('private upstream message', rejected.text)

    @patch('api.alerts.request_json')
    def test_enforce_role_tenant_owner_and_scope_before_reading(self, read):
        self.assertEqual(self.client.get(PATH.replace('staging', 'production')).status_code, 404)
        self.assertEqual(self.client.get(PATH + '&dispatch=incorrect').status_code, 422)
        self.assertEqual(self.client.get(PATH + '&after=incorrect').status_code, 422)
        for user, code in [(Principal('local-team', 'oncall'), 403),
                           (Principal('other', 'oncall', 'operator'), 404),
                           (Principal('local-team', 'colleague', 'operator'), 404)]:
            self.owner = user
            self.assertEqual(self.client.get(PATH).status_code, code)
            self.assertNotIn('alerts_enabled', self.client.get('/api/v1/incident-services').text)
        read.assert_not_called()

    @patch('api.alerts.request_json')
    def test_failed_read_is_distinct_from_an_empty_page(self, read):
        read.return_value = {'items': [], 'next': None}
        self.assertEqual(self.client.get(PATH).json(), read.return_value)
        read.return_value = {'items': [{'id': 'invalid'}]}
        self.assertEqual(self.client.get(PATH).status_code, 502)
        read.side_effect = ProviderError('NETWORK_ERROR')
        self.assertEqual(self.client.get(PATH).status_code, 503)

    def test_reject_unregistered_owner_and_duplicate_scope(self):
        def errors(*rows):
            return {issue['code'] for issue in validate_configuration({'services': list(rows)})
                    if issue['level'] == 'error'}
        self.assertFalse(errors(SERVICE))
        self.assertIn('ALERT_OWNER_NOT_REGISTERED', errors({**SERVICE, 'users': ['colleague']}))
        self.assertIn('DUPLICATE_ALERT_SCOPE', errors(SERVICE, {**SERVICE, 'tenant_id': 'other'}))

    @patch('api.alerts.request_json')
    def test_hotspot_role_scope_and_rule_authorization_precede_upstream(self, read):
        self.assertEqual(self.client.get(HOT+'&source=injected').status_code, 422)
        self.assertEqual(self.client.get(HOT+'&service=other').status_code, 422)
        self.assertEqual(self.client.get(PATH+'&rule=unknown').status_code, 403)
        self.assertEqual(self.client.get(PATH+'&rule=bad%20rule').status_code, 422)
        for user, code in [(Principal('local-team', 'oncall'), 403),
                           (Principal('other', 'oncall', 'operator'), 404),
                           (Principal('local-team', 'colleague', 'operator'), 404)]:
            self.owner = user
            self.assertEqual(self.client.get(HOT).status_code, code)
            self.assertEqual(self.client.get(PATH+'&rule=Other').status_code, code)
        read.assert_not_called()
        self.owner = Principal('local-team', 'oncall', 'operator')
        read.return_value = dict(items=[], next=None)
        cursor = str(uuid4())
        response = self.client.get(PATH+'&rule=WorkerUnavailable&after='+cursor)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(read.call_args.kwargs['params'], dict(service='worker', environment='staging',
                         source=SOURCE['source'], rule='WorkerUnavailable', after=cursor))

    @patch('api.alerts.request_json')
    def test_hotspot_contract_rejects_foreign_or_inconsistent_results(self, read):
        total = dict(firing=1000, new_jobs=1, resolved=1)
        data = dict(service='worker', environment='staging', source=SOURCE['source'], version='v2',
                    mode='observe', quality='complete', state='STORM', quota='normal', backlog=0,
                    window_start='2026-12-12T00:00:00Z', window_end='2026-12-12T00:01:00Z',
                    sampled_at='2026-12-12T00:01:01Z', total=total, rules=[dict(total, rule='WorkerUnavailable')])
        read.return_value = data
        result = self.client.get(HOT)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json(), data)
        self.assertEqual(result.headers['cache-control'], 'no-store')
        self.assertNotIn('BRIDGE_TOKEN', result.text)
        read.assert_called_once_with(SOURCE['url'], 'GET', '/internal/v1/alert-hotspots',
            params=dict(service='worker', environment='staging', source=SOURCE['source']),
            bearer_env=SOURCE['authorization_env'])
        total.update(new_instances=6, new_members=5, new_events=1)
        data['rules'][0].update(total)
        self.assertEqual(self.client.get(HOT).json(), data)
        for invalid in [dict(total=dict(total, new_events=6)), dict(total=dict(total, new_members=3)),
                        dict(source='private'), dict(service='private'), dict(version='private'),
                        dict(rules=[dict(total,rule='private')]), dict(quality='warming'),
                        dict(total=dict(total, firing=0)), dict(window_end='2026-12-12T00:01:01Z'),
                        dict(lease_token='private'), dict(total=dict(total, resolved=True))]:
            with self.subTest(invalid=invalid):
                read.return_value = dict(data, **invalid)
                rejected = self.client.get(HOT)
                self.assertEqual(rejected.status_code, 502, rejected.text)
                self.assertNotIn('private', rejected.text)
        read.return_value = dict(data, quality='degraded', state='UNKNOWN', quota='local')
        self.assertEqual(self.client.get(HOT).status_code, 200)
        read.side_effect = ProviderError('NETWORK_ERROR')
        self.assertEqual(self.client.get(HOT).status_code, 503)

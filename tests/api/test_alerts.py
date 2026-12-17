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


class AlertTests(unittest.TestCase):
    def setUp(self):
        self.owner = Principal('local-team', 'oncall', 'operator')
        self.registry = ServiceRegistry([ServiceBinding(**SERVICE)])
        self.app = create_app()
        self.app.dependency_overrides[get_workflow_service] = lambda: SimpleNamespace(services=self.registry)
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

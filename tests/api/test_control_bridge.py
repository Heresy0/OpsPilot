"""The internal bridge delivers tickets without invoking diagnosis or repair."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict

from api.auth import Principal, get_current_principal
from api.control_bridge import AlertIncident
from app_main import create_app
from incidents.contracts import IncidentCreate
from incidents.support import IncidentError
from providers.registry import ServiceBinding, ServiceRegistry
from storage.runs import MemoryRunStore, PostgresRunStore
from tests.support import TestConfig
from workflow.dependencies import get_workflow_service
from workflow.service import WorkflowService


PAYLOAD = {
    'service': 'trial-indexing', 'environment': 'production', 'service_version': 'trial-v1',
    'alertname': 'IndexingWorkerUnavailable', 'fingerprint': 'b8b07c10abb4662c',
    'starts_at': '2026-12-11T21:00:00.123456789+08:00', 'severity': 'high',
}


class ControlBridgeTests(unittest.TestCase):
    def setUp(self):
        self.principal = Principal('trial-tenant', 'trial-operator')
        config = patch.dict(os.environ, {
            'OPSPILOT_BRIDGE_TOKEN': 'bridge-test-token',
            'OPSPILOT_BRIDGE_TENANT_ID': self.principal.tenant_id,
            'OPSPILOT_BRIDGE_USER_ID': self.principal.user_id,
            'OPSPILOT_BRIDGE_SERVICE': PAYLOAD['service'],
            'OPSPILOT_BRIDGE_ENVIRONMENT': PAYLOAD['environment'],
        })
        config.start()
        self.addCleanup(config.stop)
        self.store = MemoryRunStore()
        self.service = WorkflowService('unused', store=self.store, config=TestConfig(),
                                       service_registry=self.registry(), checkpoint_recovery=False)
        self.addCleanup(self.service.close)
        app = create_app()
        app.dependency_overrides[get_workflow_service] = lambda: self.service
        app.dependency_overrides[get_current_principal] = lambda: self.principal
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.iid = str(uuid4())

    def registry(self, *, version='trial-v1', users=('trial-operator',)):
        return ServiceRegistry([ServiceBinding(
            tenant_id=self.principal.tenant_id, users=users, service=PAYLOAD['service'],
            environment=PAYLOAD['environment'], version=version,
        )])

    def put(self, payload=None, *, iid=None, token='bridge-test-token'):
        headers = {'Authorization': f'Bearer {token}'} if token else {}
        return self.client.put(f'/internal/v1/alert-incidents/{iid or self.iid}',
                               json=PAYLOAD if payload is None else payload, headers=headers)

    def test_event_delivery_is_scoped_and_only_allows_non_routing_edits(self):
        event = dict(PAYLOAD, event_id=str(uuid4()), event_revision=2, ticket_reason='threshold')
        self.assertEqual(self.put(event).status_code, 403)
        route = dict(tenant_id=self.principal.tenant_id, owner=self.principal.user_id, source='monitor',
                     service=PAYLOAD['service'], environment=PAYLOAD['environment'], version=PAYLOAD['service_version'],
                     rules=[PAYLOAD['alertname']])
        self.service.bridge_routes = (('OPSPILOT_BRIDGE_TOKEN', route),)
        for key in ('event_id', 'event_revision', 'ticket_reason'):
            self.assertEqual(self.put({k: v for k, v in event.items() if k != key}).status_code, 422)
            self.assertEqual(self.put({**event, key: None}).status_code, 422)
        for bad in [dict(source='bad'), dict(event_revision=True), dict(event_revision=0),
                    dict(ticket_reason='ignored'), dict(event_id='bad')]:
            self.assertEqual(self.put(dict(event, **bad)).status_code, 422)
        self.assertEqual(self.put(dict(event, alertname='unknown')).status_code, 403)
        self.assertEqual(self.put(event).json(), {'incident_id': self.iid})
        self.assertEqual(self.put(dict(event, event_revision=3)).status_code, 409)
        self.assertEqual(self.put(PAYLOAD).status_code, 409)
        self.assertEqual(self.put(event, iid=str(uuid4())).status_code, 409)
        path = '/api/v1/incidents/' + self.iid
        current = self.client.get(path).json()
        self.assertEqual(current['event_id'], event['event_id'])
        document = {k: current[k] for k in IncidentCreate.model_fields}
        for patch_data in (dict(service='other'), dict(service_version='different'), dict(environment='staging')):
            res = self.client.patch(path, json=dict(changes=dict(document, **patch_data), revision=1))
            self.assertEqual((res.status_code, res.json()), (409, {'detail': 'EVENT_SCOPE_IMMUTABLE'}))
        edited = self.client.patch(path, json=dict(changes=dict(document, title='值班核对'), revision=1))
        self.assertEqual(edited.json()['revision'], 2)
        self.assertEqual(self.put(event).json(), {'incident_id': self.iid})
        self.assertEqual(self.client.get(path).json(), edited.json())

    def test_retry_preserves_edits_and_never_starts_diagnosis_or_repair(self):
        response = self.put()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {'incident_id': self.iid})
        response = self.client.get(f'/api/v1/incidents/{self.iid}')
        self.assertEqual(response.status_code, 200, response.text)
        original = response.json()
        self.assertEqual(original['business_status'], 'open')
        self.assertEqual(original['reported_severity'], 'high')
        self.assertIsNone(original['latest_run_id'])
        self.assertIsNone(original['demo_case_id'])
        self.assertIn(PAYLOAD['alertname'], original['title'])
        self.assertIn(PAYLOAD['fingerprint'], original['symptoms'])
        self.assertNotIn('alert_delivery_digest', original)
        expected = datetime.fromisoformat('2026-12-11T13:00:00.123456Z')
        self.assertEqual(datetime.fromisoformat(original['occurred_at']), expected)
        self.assertEqual(datetime.fromisoformat(original['start']), expected - timedelta(minutes=15))
        self.assertEqual(datetime.fromisoformat(original['end']), expected + timedelta(minutes=30))
        changes = {key: original[key] for key in IncidentCreate.model_fields}
        edited = self.service.patch_incident(self.iid, {**changes, 'title': '值班员更新'}, 1, self.principal)

        response = self.put({**PAYLOAD, 'starts_at': '2026-12-11T13:00:00.123456789Z'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.service.get_incident(self.iid, self.principal), edited)
        self.assertEqual(self.put({**PAYLOAD, 'starts_at': '2026-12-11T13:00:00.123456788Z'}).status_code, 409)
        self.assertEqual(self.put({**PAYLOAD, 'severity': 'critical'}).status_code, 409)
        self.assertEqual(self.store.list_incidents(self.principal), [edited])
        self.assertFalse(self.store.runs)
        self.assertFalse(self.store.repair_plans)

    def test_authentication_scope_and_shape_fail_closed(self):
        with patch.dict(os.environ, {'OPSPILOT_BRIDGE_TOKEN': ''}):
            self.assertEqual(self.put().status_code, 404)
        self.assertEqual(self.put(token=None).status_code, 401)
        self.assertEqual(self.put(token='unrelated-token').status_code, 401)
        self.assertEqual(self.put(iid='not-a-uuid').status_code, 422)
        with patch.dict(os.environ, {'OPSPILOT_BRIDGE_TENANT_ID': ''}):
            self.assertEqual(self.put().status_code, 503)

        for change in ({'service': 'other-service'}, {'environment': 'staging'}, {'service_version': 'other-v1'}):
            with self.subTest(change=change):
                self.assertEqual(self.put({**PAYLOAD, **change}).status_code, 403)
        for change in ({'tenant_id': self.principal.tenant_id}, {'starts_at': '2026-12-11T13:00:00'},
                       {'starts_at': 1796994000}, {'starts_at': '2026-12-11T13:00:00+00:60'},
                       {'starts_at': '0001-01-01T00:00:00Z'}, {'alertname': 'bad\nname'}, {'severity': 'page'}):
            with self.subTest(change=change):
                self.assertEqual(self.put({**PAYLOAD, **change}).status_code, 422)
        self.service.services = self.registry(users=('different-user',))
        self.assertEqual(self.put().status_code, 403)
        self.assertFalse(self.store.incidents)

    def test_prior_delivery_is_readable_after_version_change_but_no_new_old_version_delivery(self):
        self.assertEqual(self.put().status_code, 200)
        self.service.services = self.registry(version='trial-v2')
        self.assertEqual(self.put().status_code, 200)
        self.assertEqual(self.put(iid=str(uuid4())).status_code, 403)
        self.assertEqual(self.put({**PAYLOAD, 'service_version': 'trial-v2'}).status_code, 409)
        self.service.services = self.registry(version='trial-v2', users=('different-user',))
        self.assertEqual(self.put().status_code, 403)

    def test_does_not_overwrite_other_incidents_with_the_same_uuid(self):
        payload = AlertIncident.model_validate(PAYLOAD)
        self.store.create_incident(payload.incident_document(), self.principal, incident_id=self.iid)
        self.assertEqual(self.put().status_code, 409)
        other_id = str(uuid4())
        self.store.create_incident(payload.incident_document(), Principal('other-tenant', 'other-user'),
                                   incident_id=other_id)
        self.assertEqual(self.put(iid=other_id).status_code, 404)

    def test_concurrent_deliveries_return_one_incident(self):
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: self.put(), range(8)))
        self.assertEqual([response.status_code for response in results], [200] * 8)
        self.assertEqual([response.json() for response in results], [{'incident_id': self.iid}] * 8)
        self.assertEqual([row['id'] for row in self.store.list_incidents(self.principal)], [self.iid])


@unittest.skipUnless(os.getenv('INCIDENT_TEST_POSTGRES_DSN'), 'requires isolated *_test PostgreSQL')
class PostgresControlBridgeTests(unittest.TestCase):
    def test_concurrent_delivery_is_persisted_and_immutable_across_pools(self):
        dsn = os.environ['INCIDENT_TEST_POSTGRES_DSN']
        if not conninfo_to_dict(dsn).get('dbname', '').endswith('_test'):
            self.skipTest('requires isolated *_test PostgreSQL')
        owner = Principal('bridge-' + uuid4().hex, 'operator')
        iid = str(uuid4())
        first = PostgresRunStore(dsn)
        self.addCleanup(first.close)
        second = PostgresRunStore(dsn)
        self.addCleanup(second.close)

        def cleanup():
            with first.pool.connection() as conn:
                conn.execute('DELETE FROM incidents WHERE id=%s AND tenant_id=%s AND user_id=%s',
                             (iid, owner.tenant_id, owner.user_id))

        self.addCleanup(cleanup)
        payload = AlertIncident.model_validate(PAYLOAD)
        document, digest = payload.incident_document(), payload.delivery_digest()

        def deliver(index):
            store = first if index % 2 else second
            return store.put_alert_incident(iid, document, digest, owner, version_matches=True)

        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(list(pool.map(deliver, range(8))), [iid] * 8)
        edited = first.patch_incident(iid, {**document, 'title': '值班员更新'}, 1, owner)
        self.assertEqual(second.put_alert_incident(iid, document, digest, owner, version_matches=False), iid)
        self.assertEqual(second.list_incidents(owner), [edited])
        with self.assertRaisesRegex(IncidentError, 'ALERT_INCIDENT_DELIVERY_CONFLICT'):
            second.put_alert_incident(iid, document, 'a' * 64, owner, version_matches=True)

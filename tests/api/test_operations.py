from types import SimpleNamespace
import unittest
from uuid import uuid4
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from api.auth import Principal, get_current_principal
from app_main import create_app
from workflow.dependencies import get_workflow_service
from providers.registry import ServiceBinding, ServiceRegistry
from workflow.queueing import configured_capacity, queue_limits


class QueueLimitsTests(unittest.TestCase):
    @patch.dict('os.environ', clear=True)
    def test_off_by_default_and_configured_at_preflight(self):
        self.assertEqual(queue_limits(configured_capacity()), (1, 100, 0))
        cfg = {'OPSPILOT_MAX_PENDING':'10', 'OPSPILOT_SERVICE_MAX_AUTO_PENDING':'3'}
        with patch.dict('os.environ', cfg):
            self.assertEqual(queue_limits(configured_capacity()), (1, 10, 3))
        for key, value in [('OPSPILOT_SERVICE_MAX_AUTO_PENDING', '-1'),
                           ('OPSPILOT_SERVICE_MAX_AUTO_PENDING', '11'),
                           ('OPSPILOT_SERVICE_MAX_AUTO_PENDING', 'x'),
                           ('OPSPILOT_SERVICE_CONCURRENCY','3'),
                           ('OPSPILOT_MAX_PENDING','0')]:
            with self.subTest(key=key, value=value), patch.dict('os.environ', {**cfg,key:value}):
                with self.assertRaises(ValueError):
                    queue_limits(configured_capacity())


class OperationsAPITests(unittest.TestCase):
    def setUp(self):
        self.actor=Principal('team','alice','operator')
        endpoint=dict(url='http://localhost:8090',owner='alice',source='worker',authorization_env='READ',retry_env='RETRY')
        binding=ServiceBinding('team',('alice','other'),'worker','staging','v1',observations=dict(alerts=endpoint))
        self.backend=SimpleNamespace(queue=Mock(),services=ServiceRegistry([binding]))
        app=create_app()
        app.dependency_overrides[get_current_principal]=lambda:self.actor
        app.dependency_overrides[get_workflow_service]=lambda:self.backend
        self.client=TestClient(app)
        self.addCleanup(self.client.close)

    def test_queue_availability_and_access(self):
        path='/api/v1/incidents/'+str(uuid4())+'/queue'
        self.assertTrue(self.client.get('/api/v1/incident-services').json()['queue_enabled'])
        self.assertEqual(self.client.post(path,json=dict(request_key='one',execution_mode='live')).status_code,422)
        self.actor=Principal('team','alice','user')
        self.assertEqual(self.client.post(path,json=dict(request_key='one')).status_code,403)
        self.backend.queue.submit.assert_not_called()
        self.backend.queue=None
        self.assertEqual(self.client.get('/api/v1/diagnosis-queue').json(),dict(enabled=False,items=[]))

    @patch('api.alerts.request_json')
    def test_retry_does_not_accept_client_actor_or_other_owner(self,read):
        alert_id=str(uuid4())
        path='/api/v1/alerts/'+alert_id+'/retry?service=worker&environment=staging'
        read.return_value={'queued':True}
        self.assertEqual(self.client.post(path,json={'reason':'fixed mapping','actor':'forged'}).status_code,202)
        read.assert_called_once_with('http://localhost:8090','POST','/internal/v1/alerts/'+alert_id+'/retry',
                                     bearer_env='RETRY',json_body=dict(actor='alice',reason='fixed mapping'))
        self.actor=Principal('team','other','operator')
        self.assertEqual(self.client.post(path,json={'reason':'retry'}).status_code,403)
        self.assertEqual(read.call_count,1)

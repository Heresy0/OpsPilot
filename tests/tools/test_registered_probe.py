"""Probe registered observations without models, persistence or external operations."""
from datetime import datetime, timezone
import json
import unittest

import httpx

from api.auth import Principal
from providers.observations import HTTPObservationProvider
from providers.registry import ServiceBinding, ServiceRegistry
from scripts.probe_registered_service import probe


class RegisteredProbeTests(unittest.TestCase):
    def setup_registry(self, *, logs=True, owners=True, fail=False, second_metric=False):
        self.now = datetime(2026, 10, 9, 12, tzinfo=timezone.utc)
        self.calls = []
        observations = {
            'prometheus': {'url': 'http://127.0.0.1:9090'}, 'loki': {'url': 'http://127.0.0.1:3100'},
            'metrics': {'workers_active': {'query': 'sum(workers)', 'unit': 'workers'}},
            'log_queries': {'resource': '{service="worker"}'},
            'log_mapping': {'event_only': True, 'event_allowlist': ['indexing.worker.started']},
            'owners': [{'timestamp': self.now.isoformat(), 'team': 'alice', 'aliases': ['enterprise-indexing']}]
                      if owners else [],
            'runbooks': [{'timestamp': self.now.isoformat(), 'text': 'enterprise-indexing Worker 检查手册', 'versions': ['v1']}],
        }
        if second_metric:
            observations['metrics']['queue_depth'] = {'query': 'sum(queue)', 'unit': 'jobs'}
        binding = ServiceBinding('team_a', ('alice',), 'enterprise-indexing', 'staging', 'v1', observations=observations)
        def reply(request):
            self.calls.append(request)
            self.assertEqual(request.method, 'GET')
            if fail:
                return httpx.Response(503)
            if request.url.path == '/api/v1/query_range':
                results = [] if second_metric and request.url.params['query'] == 'sum(queue)' else [
                    {'values': [[float(request.url.params['start']), '1']]}]
                return httpx.Response(200, json={'status': 'success', 'data': {'resultType': 'matrix', 'result': results}})
            values = [[str(int(self.now.timestamp() * 1e9)), json.dumps({'event': 'indexing.worker.started',
                       'message': 'hidden text', 'token': 'private-token'})]] if logs else []
            return httpx.Response(200, json={'status': 'success', 'data': {'resultType': 'streams', 'result': [{'values': values}]}})
        return ServiceRegistry([binding], provider_factory=lambda *args: HTTPObservationProvider(
            *args, transport=httpx.MockTransport(reply)))

    def test_free_probe_uses_all_existing_checks_refs_scope_and_one_shared_counter(self):
        registry = self.setup_registry()
        report = probe(registry, Principal('team_a', 'alice', 'operator'), 'enterprise-indexing', minutes=1440, now=self.now)
        self.assertEqual(report['status'], 'passed')
        self.assertEqual(len(report['checks']), 4)
        self.assertTrue(all(c['validated_references'] == 1 for c in report['checks']))
        self.assertEqual(report['run_summary']['model_calls'], 0)
        self.assertEqual(report['run_summary']['tool_calls'], 4)
        self.assertFalse(report['diagnosis_performed'])
        self.assertFalse(report['repairs_performed'])
        self.assertNotIn('private-token', json.dumps(report))
        self.assertNotIn('hidden text', json.dumps(report))
        metric_start = float(self.calls[0].url.params['start'])
        self.assertEqual(self.now.timestamp() - metric_start, 300)
        self.assertEqual(self.calls[1].url.params['limit'], '51')

    def test_empty_logs_and_owner_are_gaps_not_success_or_model_fallback(self):
        registry = self.setup_registry(logs=False, owners=False)
        report = probe(registry, Principal('team_a', 'alice'), 'enterprise-indexing', now=self.now)
        self.assertEqual(report['status'], 'partial')
        self.assertIn('logs/resource: NO_MATCHING_OBSERVATIONS', report['gaps'])
        self.assertIn('owner: NO_MATCHING_OBSERVATIONS', report['gaps'])
        self.assertEqual(report['run_summary']['model_calls'], 0)

    def test_http_failure_remains_error_and_does_not_become_empty(self):
        registry = self.setup_registry(fail=True)
        report = probe(registry, Principal('team_a', 'alice'), 'enterprise-indexing', now=self.now)
        self.assertEqual(report['status'], 'partial')
        self.assertIn('metrics/workers_active: PROVIDER_HTTP_ERROR', report['gaps'])
        self.assertEqual(report['checks'][0]['status'], 'error')

    def test_scope_and_window_rejections_do_not_send_requests(self):
        registry = self.setup_registry()
        for principal, minutes in ((Principal('team_a', 'bob'), 60), (Principal('other', 'alice'), 60),
                                   (Principal('team_a', 'alice'), 1441)):
            with self.assertRaises(ValueError):
                probe(registry, principal, 'enterprise-indexing', minutes=minutes, now=self.now)
        self.assertEqual(self.calls, [])

    def test_one_missing_metric_cannot_be_hidden_by_another_valid_series(self):
        registry = self.setup_registry(second_metric=True)
        report = probe(registry, Principal('team_a', 'alice'), 'enterprise-indexing', now=self.now)
        self.assertEqual(report['status'], 'partial')
        self.assertIn('metrics: NO_SAMPLES_FOR_queue_depth', report['gaps'])


class RegisteredReadinessProbeTests(unittest.TestCase):
    paths = ('/health/ready', '/erp/health/ready', '/mes/health/ready')
    statuses = {'database': 'up', 'redis': 'up', 'milvus': 'up'}

    def setUp(self):
        self.calls = []
        self.principal = Principal('team_a', 'alice', 'operator')

    def run_probe(self, replies):
        readiness = {'url': 'https://readiness.example.test:8443', 'workspaces': [
            {'path': path, **({'work_order_source': 'OpenMES'} if path == self.paths[2] else {})}
            for path in self.paths]}
        binding = ServiceBinding('team_a', ('alice',), 'sopilot-tokyo', 'production', 'v1',
                                 observations={'readiness': readiness})

        def reply(request):
            self.calls.append(request)
            self.assertEqual(request.method, 'GET')
            self.assertEqual((request.url.scheme, request.url.host, request.url.port),
                             ('https', 'readiness.example.test', 8443))
            self.assertFalse(request.url.query)
            self.assertNotIn('Authorization', request.headers)
            outcome = replies[request.url.path]
            if isinstance(outcome, type) and issubclass(outcome, httpx.RequestError):
                raise outcome('private-connection-detail', request=request)
            return outcome

        registry = ServiceRegistry([binding], provider_factory=lambda *args: HTTPObservationProvider(
            *args, transport=httpx.MockTransport(reply)))
        report = probe(registry, self.principal, 'sopilot-tokyo', 'production')
        self.assertEqual([request.url.path for request in self.calls], list(self.paths))
        self.assertEqual([check['path'] for check in report['checks']], list(self.paths))
        self.assertEqual([check['workspace'] for check in report['checks']], ['/', '/erp/', '/mes/'])
        self.assertTrue(all(check['tool'] == 'get_service_readiness' for check in report['checks']))
        self.assertEqual(report['run_summary']['model_calls'], 0)
        self.assertEqual(report['run_summary']['tool_calls'], 3)
        return report

    def test_three_ready_workspaces_keep_mes_work_order_source_unverified(self):
        report = self.run_probe({path: httpx.Response(200, json={
            'status': 'ok', **self.statuses, 'details': 'private-response-detail',
            'work_order_source': 'unexpected-reporting-value'}) for path in self.paths})

        for check in report['checks']:
            self.assertEqual(check['http_status'], 200)
            self.assertEqual(check['status'], 'passed')
            self.assertEqual(check['dependencies'], self.statuses)
            self.assertIsNone(check['reason'])
        self.assertNotIn('work_order_source', report['checks'][0])
        self.assertNotIn('work_order_source', report['checks'][1])
        self.assertEqual(report['checks'][2]['work_order_source'], {
            'name': 'OpenMES', 'status': 'unverified', 'reason': 'AUTHORIZED_PROBE_NOT_CONFIGURED'})
        self.assertEqual(report['status'], 'partial')
        self.assertEqual(len(report['gaps']), 1)
        self.assertNotIn('private-response-detail', json.dumps(report))
        self.assertNotIn('unexpected-reporting-value', json.dumps(report))

    def test_dependency_http_and_unverified_results_keep_status_and_known_fields(self):
        report = self.run_probe({
            self.paths[0]: httpx.Response(503, json={'status': 'unavailable', **self.statuses, 'redis': 'down'}),
            self.paths[1]: httpx.Response(404, text='private-http-error'),
            self.paths[2]: httpx.Response(200, json={'status': 'ok', 'database': 'up', 'redis': 'private-status'}),
        })
        ready, erp, mes = report['checks']

        self.assertEqual((ready['http_status'], ready['status']), (503, 'dependency_error'))
        self.assertEqual(ready['dependencies'], {**self.statuses, 'redis': 'down'})
        self.assertEqual((erp['http_status'], erp['status']), (404, 'http_error'))
        self.assertEqual(erp['dependencies'], dict.fromkeys(self.statuses, 'unverified'))
        self.assertEqual((mes['http_status'], mes['status']), (200, 'unverified'))
        self.assertEqual(mes['dependencies'], {'database': 'up', 'redis': 'unverified', 'milvus': 'unverified'})
        self.assertTrue(all(check['reason'] for check in report['checks']))
        self.assertNotIn('private-http-error', json.dumps(report))
        self.assertNotIn('private-status', json.dumps(report))

    def test_transport_failures_have_no_http_status_and_redirects_are_not_followed(self):
        report = self.run_probe({
            self.paths[0]: httpx.ConnectError,
            self.paths[1]: httpx.ReadTimeout,
            self.paths[2]: httpx.Response(302, headers={'Location': 'https://other.example.test/'}),
        })

        for check in report['checks'][:2]:
            self.assertIsNone(check['http_status'])
            self.assertEqual(check['status'], 'connection_failed')
            self.assertEqual(check['dependencies'], dict.fromkeys(self.statuses, 'unverified'))
            self.assertTrue(check['reason'])
        self.assertEqual((report['checks'][2]['http_status'], report['checks'][2]['status']), (302, 'http_error'))
        self.assertNotIn('private-connection-detail', json.dumps(report))

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch

import httpx
from pydantic import ValidationError

from api.auth import Principal
from evidence.contracts import ChangesArgs
from providers.configuration import ServiceConfig
from providers.errors import ProviderError
from providers.observations import HTTPObservationProvider
from providers.registry import ServiceBinding, ServiceRegistry
from runtime.context import RunContext
from tools.executor import ToolExecutor


class ControlDeploymentsTests(TestCase):
    def setUp(self):
        self.principal = Principal('tenant', 'alice')
        self.start = datetime(2026, 12, 11, tzinfo=timezone.utc)
        self.end = self.start + timedelta(hours=1)
        self.binding = ServiceBinding('tenant', ('alice',), 'worker', 'production', 'v2', observations={
            'deployments': {'url': 'https://control.internal', 'authorization_env': 'TEST_DEPLOYMENT_READ_TOKEN'},
        })
        self.ticket = ServiceRegistry([self.binding]).ticket({
            'id': 'incident', 'title': 'worker stopped', 'symptoms': 'jobs not progressing',
            'service': self.binding.service, 'environment': self.binding.environment,
            'service_version': self.binding.version, 'start': self.start.isoformat(), 'end': self.end.isoformat(),
        }, self.principal)
        self.enterContext(patch.dict('os.environ', {'TEST_DEPLOYMENT_READ_TOKEN': 'test-read-key'}))

    def record(self, **fields):
        return {'deployment_id': 'job:123', 'service': 'worker', 'environment': 'production',
                'version': 'v1', 'occurred_at': '2026-12-11T00:20:07.624315Z',
                'url': 'https://ci.example/workflows/123', **fields}

    def provider(self, reply, binding=None):
        return HTTPObservationProvider(binding or self.binding, self.ticket, self.principal,
                                       transport=httpx.MockTransport(reply))

    def test_scoped_release_becomes_citable_observation(self):
        def reply(request):
            self.assertEqual(request.method, 'GET')
            self.assertEqual(request.url.path, '/internal/v1/deployments')
            self.assertEqual(request.headers['Authorization'], 'Bearer test-read-key')
            self.assertEqual(dict(request.url.params), {
                'service': 'worker', 'environment': 'production',
                'start': self.start.isoformat(), 'end': self.end.isoformat(),
            })
            return httpx.Response(200, json={'items': [self.record(internal_header='unused')]})

        for category in (None, 'deployment'):
            with self.subTest(category=category):
                executor = ToolExecutor(self.provider(reply), self.principal, self.ticket.scope, RunContext())
                result = executor.execute('get_recent_changes', {
                    'start': self.start.isoformat(), 'end': self.end.isoformat(), 'category': category,
                })
                self.assertEqual(result.status, 'ok')
                self.assertFalse(result.truncated)
                observation, = result.evidence
                self.assertEqual(observation.kind, 'observation')
                self.assertEqual(observation.data_version, 'v2')
                self.assertEqual(observation.observed_from, datetime(2026, 12, 11, 0, 20, 7, 624315, timezone.utc))
                self.assertEqual(observation.payload['deployment_version'], 'v1')
                self.assertEqual(observation.payload['source_type'], 'cicd_deployment')
                self.assertEqual(observation.payload['source_url'], 'https://ci.example/workflows/123')
                self.assertIn('summary', observation.allowed_field_paths)
                self.assertIn('source_url', observation.allowed_field_paths)
                for private in ('test-read-key', 'TEST_DEPLOYMENT_READ_TOKEN', 'control.internal', 'internal_header'):
                    self.assertNotIn(private, result.model_dump_json())

    def test_registered_changes_remain_available_and_merge_with_releases(self):
        change = {'timestamp': '2026-12-11T08:30:00+08:00', 'summary': '新配置', 'category': 'configuration'}
        binding = replace(self.binding, observations={**self.binding.observations, 'changes': [change]})
        calls = []

        def reply(request):
            calls.append(request)
            return httpx.Response(200, json={'items': [self.record()]})

        provider = self.provider(reply, binding)
        args = ChangesArgs(start=self.start, end=self.end)
        rows, truncated = provider.query('get_recent_changes', args, self.ticket.scope)
        self.assertEqual([row['category'] for row in rows], ['configuration', 'deployment'])
        self.assertFalse(truncated)
        rows, truncated = provider.query('get_recent_changes', args.model_copy(update={'category': 'configuration'}),
                                         self.ticket.scope)
        self.assertEqual([row['summary'] for row in rows], ['新配置'])
        self.assertFalse(truncated)
        static_only = self.provider(reply, replace(self.binding, observations={'changes': [change]}))
        self.assertEqual(static_only.query('get_recent_changes', args, self.ticket.scope), (rows, False))
        self.assertEqual(len(calls), 1)

    def test_invalid_responses_do_not_create_evidence(self):
        variants = [
            {'service': 'other-worker'},
            {'environment': 'staging'},
            {'occurred_at': '2026-12-11T00:59:00'},
            {'occurred_at': '2026-12-10T23:59:59Z'},
            {'occurred_at': '2026-12-11T01:00:00.000000001Z'},
            {'deployment_id': ''},
            {'version': 'v1\0'},
            {'url': 'javascript:alert(1)'},
            {'url': 'https://user:password@ci.example/123'},
            {'url': 'https://ci.example/123?token=private'},
            {'url': 'https://ci.example/123#token'},
        ]
        valid = self.record()
        cases = [None, {'items': None}, {'items': [valid, valid]}, {'items': [valid] * 11}]
        cases.extend({'items': [valid, self.record(**{'deployment_id': 'job:456', **fields})]} for fields in variants)
        args = ChangesArgs(start=self.start, end=self.end)
        for body in cases:
            with self.subTest(body=body):
                provider = self.provider(lambda _: httpx.Response(200, json=body))
                with self.assertRaises(ProviderError) as raised:
                    provider.query('get_recent_changes', args, self.ticket.scope)
                self.assertEqual(raised.exception.code, 'PROVIDER_FORMAT_INVALID')

    def test_outside_query_and_missing_auth_are_rejected_before_http(self):
        provider = self.provider(lambda _: self.fail('invalid query reached HTTP'))
        args = ChangesArgs(start=self.start - timedelta(minutes=1), end=self.end)
        with self.assertRaises(ProviderError) as raised:
            provider.query('get_recent_changes', args, self.ticket.scope)
        self.assertEqual(raised.exception.code, 'WINDOW_DENIED')
        with patch.dict('os.environ', {'TEST_DEPLOYMENT_READ_TOKEN': ''}):
            with self.assertRaises(ProviderError) as raised:
                provider.query('get_recent_changes', ChangesArgs(start=self.start, end=self.end), self.ticket.scope)
        self.assertEqual(raised.exception.code, 'PROVIDER_AUTH_MISSING')

    def test_full_page_and_empty_results_have_different_coverage(self):
        records = [self.record(deployment_id=f'job:{index}') for index in range(10)]
        for returned in ([], records):
            with self.subTest(count=len(returned)):
                provider = self.provider(lambda _: httpx.Response(200, json={'items': returned}))
                rows, truncated = provider.query('get_recent_changes', ChangesArgs(start=self.start, end=self.end),
                                                  self.ticket.scope)
                self.assertEqual(len(rows), len(returned))
                self.assertEqual(truncated, bool(returned))

    def test_registration_is_optional_and_requires_a_bearer_env_when_present(self):
        row = {'tenant_id': 'tenant', 'users': ['alice'], 'service': 'worker',
               'environment': 'production', 'version': 'v2'}
        self.assertIsNone(ServiceConfig.model_validate(row).observations.deployments)
        configured = ServiceConfig.model_validate({**row, 'observations': self.binding.observations})
        self.assertEqual(configured.observations.deployments.authorization_env, 'TEST_DEPLOYMENT_READ_TOKEN')
        with self.assertRaises(ValidationError):
            ServiceConfig.model_validate({**row, 'observations': {'deployments': {'url': 'https://control.internal'}}})

"""MCP wire contract, scope isolation and registered-service startup checks."""
import asyncio
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from api.auth import Principal
from evidence.contracts import SINGLE_TOOLS, ToolResult
from providers.errors import ProviderError
from providers.fixtures import FixtureProvider
from providers.registry import ServiceBinding, ServiceRegistry
from incident_mcp.server import argument_parser, build_provider, create_server, SCOPE_URI

HAS_MCP = importlib.util.find_spec('mcp') is not None
ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(HAS_MCP, 'Install requirements-mcp.txt to run MCP protocol tests')
class MCPProtocolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.principal = Principal('synthetic_demo', 'mcp_reader')
        self.provider = FixtureProvider('case_001', self.principal)
        self.scope = self.provider.ticket().scope
        self.window = {key: getattr(self.scope, key).isoformat() for key in ('start', 'end')}

    def check_result(self, response, status):
        data = response.structuredContent
        self.assertEqual(data['status'], status)
        self.assertEqual(response.isError, status == 'error')
        self.assertEqual(json.loads(response.content[0].text), data)
        ToolResult.model_validate_json(json.dumps(data))
        return data

    async def test_real_stdio_lists_scope_and_calls_all_six_tools(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        # No PYTHONPATH or cwd dependency: the repository wrapper bootstraps itself.
        parameters = StdioServerParameters(command=sys.executable,
            args=[str(ROOT / 'mcp_server.py'), '--demo', '--case', 'case_001'],
            cwd=tempfile.gettempdir(), env={'PYTHONIOENCODING': 'utf-8'})
        async with stdio_client(parameters) as (read, write):
            async with ClientSession(read, write) as session:
                initialized = await session.initialize()
                self.assertEqual(initialized.serverInfo.name, 'it-incident-tools')
                tools = (await session.list_tools()).tools
                self.assertEqual({tool.name for tool in tools}, SINGLE_TOOLS)
                for tool in tools:
                    self.assertTrue(tool.annotations.readOnlyHint)
                    self.assertFalse(tool.inputSchema['additionalProperties'])
                    self.assertIsNotNone(tool.outputSchema)
                resources = (await session.list_resources()).resources
                self.assertEqual(str(resources[0].uri), SCOPE_URI)
                scope = json.loads((await session.read_resource(SCOPE_URI)).contents[0].text)
                self.assertTrue(scope['synthetic'])
                self.assertEqual(scope['scope']['service'], self.scope.service)
                self.assertNotIn('tenant_id', scope['scope'])
                calls = {
                    'get_service_metrics': {**self.window, 'metrics': ['db_cpu']},
                    'get_service_logs': {**self.window, 'category': 'dependency'},
                    'get_recent_changes': self.window,
                    'get_service_owner': {'alias': self.scope.service},
                    'search_runbooks': {'query': 'timeout'},
                    'search_incidents': {'symptoms': 'latency'},
                }
                for name, arguments in calls.items():
                    with self.subTest(tool=name):
                        result = self.check_result(await session.call_tool(name, arguments), 'ok')
                        evidence = result['evidence'][0]
                        self.assertTrue(evidence['hash'])
                        self.assertTrue(evidence['reference_options'])
                # Identical requests belong to separate MCP calls, not a stale diagnosis ledger.
                self.check_result(await session.call_tool('get_service_metrics', calls['get_service_metrics']), 'ok')

    async def test_invalid_scope_filters_and_unknown_tools_return_safe_errors(self):
        from mcp.shared.memory import create_connected_server_and_client_session
        async with create_connected_server_and_client_session(create_server(self.provider, self.principal)) as session:
            cases = [
                ('get_service_owner', {'alias': 'unregistered-service'}, 'SERVICE_DENIED'),
                ('get_service_owner', {'alias': self.scope.service, 'tenant_id': 'secret-input'}, 'INVALID_ARGUMENTS'),
                ('get_service_metrics', {**self.window, 'start': '2026-09-14T09:00:00Z', 'metrics': ['db_cpu']}, 'WINDOW_DENIED'),
                ('get_service_logs', {**self.window, 'category': 'dependency', 'level': 123}, 'INVALID_ARGUMENTS'),
                ('restart_service', {}, 'TOOL_DENIED'),
            ]
            with patch.object(self.provider, 'query', wraps=self.provider.query) as query:
                for name, args, code in cases:
                    with self.subTest(code=code):
                        response = await session.call_tool(name, args)
                        result = self.check_result(response, 'error')
                        self.assertEqual(result['error']['code'], code)
                        self.assertNotIn('secret-input', response.content[0].text)
                query.assert_not_called()
            self.check_result(await session.call_tool('search_runbooks', {'query': 'zzzz_no_matching_terms'}), 'empty')

    async def test_registered_capabilities_hide_unconfigured_channels_and_private_queries(self):
        from mcp.shared.memory import create_connected_server_and_client_session
        principal = Principal('tenant', 'alice')
        binding = ServiceBinding('tenant', ('alice',), self.scope.service, 'staging', self.scope.service_version,
            observations={'prometheus': {'url': 'http://127.0.0.1:9090'},
                'metrics': {'queue_depth': {'query': 'private_query', 'unit': 'jobs'}}})
        snapshot = {'id': 'test', 'title': 'test', 'symptoms': 'test', 'service': self.scope.service,
            'environment': 'staging', 'service_version': self.scope.service_version, **self.window}
        provider = ServiceRegistry([binding]).provider(snapshot, principal)
        async with create_connected_server_and_client_session(create_server(provider, principal)) as session:
            tools = (await session.list_tools()).tools
            serialized = str([tool.model_dump() for tool in tools])
            self.assertNotIn('private_query', serialized)
            self.assertNotIn('127.0.0.1', serialized)
            self.assertNotIn('get_service_logs', {tool.name for tool in tools})
            metrics = next(tool for tool in tools if tool.name == 'get_service_metrics')
            self.assertEqual(metrics.inputSchema['properties']['metrics']['items']['enum'], ['queue_depth'])
            with patch.object(provider, 'query', side_effect=AssertionError('Unauthorized read')) as query:
                response = await session.call_tool('get_service_metrics', {**self.window, 'metrics': ['db_cpu']})
                self.assertEqual(self.check_result(response, 'error')['error']['code'], 'METRIC_NOT_REGISTERED')
                self.check_result(await session.call_tool('get_service_logs', {**self.window, 'category': 'resource'}), 'error')
                query.assert_not_called()

    async def test_concurrent_calls_have_independent_executors_and_budgets(self):
        from mcp.shared.memory import create_connected_server_and_client_session
        async with create_connected_server_and_client_session(create_server(self.provider, self.principal)) as session:
            results = await asyncio.gather(*[session.call_tool('get_service_metrics',
                {**self.window, 'metrics': ['db_cpu']}) for _ in range(2)])
            for response in results:
                self.check_result(response, 'ok')

    async def test_unexpected_exception_does_not_leak_internal_details(self):
        from mcp.shared.memory import create_connected_server_and_client_session
        server = create_server(self.provider, self.principal)
        async with create_connected_server_and_client_session(server) as session:
            with patch('incident_mcp.server.ToolExecutor.execute', side_effect=RuntimeError('token=secret-input')):
                response = await session.call_tool('get_service_owner', {'alias': self.scope.service})
            self.assertEqual(self.check_result(response, 'error')['error']['code'], 'INTERNAL_ERROR')
            self.assertNotIn('secret-input', str(response))

    def test_provider_rejects_cross_identity_server_construction(self):
        with self.assertRaises(ProviderError):
            create_server(self.provider, Principal('other-tenant', 'mcp_reader'))


class MCPStartupTests(unittest.TestCase):
    def setUp(self):
        self.parser = argument_parser()

    def test_demo_needs_no_identity_and_rejects_scope_overrides(self):
        with patch.dict(os.environ, {'INCIDENT_BEARER_TOKEN': ''}), patch('incident_mcp.server.load_environment') as load:
            provider, principal = build_provider(self.parser.parse_args(['--demo']), self.parser)
            self.assertEqual(provider.ticket().scope.user_id, principal.user_id)
            load.assert_not_called()
        with self.assertRaises(SystemExit):
            build_provider(self.parser.parse_args(['--demo', '--service', 'other']), self.parser)

    def test_registered_startup_requires_real_token_registered_identity_and_aware_window(self):
        with tempfile.TemporaryDirectory() as directory:
            auth = Path(directory) / 'auth.json'
            services = Path(directory) / 'services.json'
            auth.write_text(json.dumps({'principals': [{'tenant_id': 'tenant', 'user_id': 'alice',
                'token_sha256': hashlib.sha256(b'test-token').hexdigest()}]}), encoding='utf-8')
            services.write_text(json.dumps({'services': [{'tenant_id': 'tenant', 'users': ['alice'],
                'service': 'checkout-api', 'environment': 'staging', 'version': 'v1'}]}), encoding='utf-8')
            argv = ['--registered', '--service', 'checkout-api', '--environment', 'staging',
                '--service-version', 'v1', '--start', '2026-10-30T00:00:00Z', '--end', '2026-10-30T00:30:00Z']
            env = {'INCIDENT_AUTH_FILE': str(auth), 'INCIDENT_SERVICES_FILE': str(services),
                'INCIDENT_BEARER_TOKEN': 'test-token'}
            with patch.dict(os.environ, env), patch('incident_mcp.server.load_environment'):
                provider, principal = build_provider(self.parser.parse_args(argv), self.parser)
                self.assertEqual(principal, Principal('tenant', 'alice'))
                self.assertEqual(provider.ticket().scope.service, 'checkout-api')
                with patch.dict(os.environ, {'INCIDENT_BEARER_TOKEN': ''}), self.assertRaises(SystemExit):
                    build_provider(self.parser.parse_args(argv), self.parser)
                from fastapi import HTTPException
                with patch.dict(os.environ, {'INCIDENT_BEARER_TOKEN': 'invalid'}), self.assertRaises(HTTPException):
                    build_provider(self.parser.parse_args(argv), self.parser)
                with self.assertRaises(ProviderError):
                    build_provider(self.parser.parse_args([*argv, '--service', 'other-service']), self.parser)
                from pydantic import ValidationError
                with self.assertRaises(ValidationError):
                    build_provider(self.parser.parse_args([*argv, '--start', '2026-10-30T00:00:00']), self.parser)

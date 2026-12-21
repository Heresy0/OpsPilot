"""通过本地 MCP 标准输入输出，提供一个由服务端授权的故障排查范围。"""
import argparse
import asyncio
import json
import logging
import os

import anyio
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError

from api.auth import Principal, get_current_principal
from config.incident import load_environment
from evidence.contracts import ToolResult
from providers.configuration import ServiceConfigurationError
from providers.errors import ProviderError
from providers.fixtures import FixtureProvider
from providers.registry import ServiceRegistry
from runtime.context import Limits, RunContext
from tools.executor import ToolExecutor


# 一次请求允许重试一次数据源读取。使用 RAG 时，查询向量生成也可重试一次。
# 这些预算上限仅适用于单次 MCP 工具调用。
CALL_LIMITS = Limits(model_calls=2, tool_calls=2, web_calls=0, seconds=30,
                     reserve_model_calls=0, reserve_seconds=0)
SCOPE_URI = 'incident://scope'


def create_server(provider, principal):
    from mcp import types
    from mcp.server.lowlevel import Server
    from mcp.server.lowlevel.helper_types import ReadResourceContents

    scope = provider.ticket().scope
    provider.authorize(principal, scope)

    def executor():
        return ToolExecutor(provider, principal, scope,
            RunContext(limits=CALL_LIMITS, scope=scope.model_dump(mode='json')), role='single')

    catalog = executor()
    scope_info = {
        'synthetic': isinstance(provider, FixtureProvider),
        'provider': provider.name,
        'scope': scope.model_dump(mode='json', exclude={'tenant_id', 'user_id'}),
        'capabilities': catalog.capabilities(generic=True),
    }
    scope_text = json.dumps(scope_info, ensure_ascii=False)
    definitions = {item['function']['name']: item['function'] for item in catalog.schemas(generic=True)}
    server = Server('it-incident-tools', version='0.1.0', instructions=(
        '只读故障取证工具。读取 incident://scope 可查看固定的服务、环境、版本、授权时间窗口和可用渠道。'
        '工具参数无法更改身份、端点或授权范围。'
        '查空不足以证明服务正常，请保留截断状态和数据源限制。'
        '每次调用有独立预算，整体调查预算由宿主控制。'
        + scope_text))

    @server.list_tools()
    async def list_tools():
        return [types.Tool(name=name, description=item['description'] + '\n授权范围\n' + scope_text,
            inputSchema=item['parameters'], outputSchema=ToolResult.model_json_schema(),
            annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                idempotentHint=True, openWorldHint=not scope_info['synthetic']))
            for name, item in definitions.items()]

    def execute(name, arguments):
        try:
            if name not in definitions:
                return ToolExecutor.rejected('TOOL_DENIED')
            return executor().execute(name, arguments)
        except Exception:
            # 拦截异常，避免 SDK 把异常详情放入公开的工具结果。
            logging.getLogger(__name__).error('MCP tool failed unexpectedly: %s', name)
            return ToolExecutor.rejected('INTERNAL_ERROR')

    # 现有校验器只返回安全错误码，不回显输入值。
    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        result = await anyio.to_thread.run_sync(execute, name, arguments)
        return types.CallToolResult(content=[types.TextContent(type='text', text=result.model_dump_json())],
            structuredContent=result.model_dump(mode='json'), isError=result.status == 'error')

    @server.list_resources()
    async def list_resources():
        return [types.Resource(uri=SCOPE_URI, name='Authorized incident scope', mimeType='application/json',
            description='固定的服务、环境、版本、授权时间窗口和公开的能力元数据。')]

    @server.read_resource()
    async def read_resource(uri):
        if str(uri) != SCOPE_URI:
            raise ValueError('RESOURCE_NOT_FOUND')
        return [ReadResourceContents(scope_text, mime_type='application/json')]

    return server


def argument_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--demo', action='store_true', help='使用离线合成观测，无需凭据')
    mode.add_argument('--registered', action='store_true', help='使用 INCIDENT_BEARER_TOKEN 读取已登记服务')
    parser.add_argument('--case', help='合成案例目录中的 ID，仅用于演示模式，默认为 case_001')
    parser.add_argument('--service')
    parser.add_argument('--environment', choices=['staging', 'production'])
    parser.add_argument('--service-version')
    parser.add_argument('--start', help='授权窗口的开始时间，使用带时区的 ISO 8601 格式')
    parser.add_argument('--end', help='授权窗口的结束时间，使用带时区的 ISO 8601 格式，窗口最长 24 小时')
    return parser


def build_provider(args, parser):
    fields = ('service', 'environment', 'service_version', 'start', 'end')
    if args.demo:
        if any(getattr(args, field) is not None for field in fields):
            parser.error('Service/window options require --registered; demo scope comes from the case catalog.')
        principal = Principal('synthetic_demo', 'mcp_reader')
        return FixtureProvider(args.case or 'case_001', principal), principal
    if not all(getattr(args, field) for field in fields):
        parser.error('--registered requires --service, --environment, --service-version, --start and --end.')
    if args.case is not None:
        parser.error('--case is only supported with --demo.')
    load_environment()
    token = os.getenv('INCIDENT_BEARER_TOKEN', '')
    if not token:
        parser.error('INCIDENT_BEARER_TOKEN is required for registered service reads.')
    principal = get_current_principal(HTTPAuthorizationCredentials(scheme='Bearer', credentials=token))
    snapshot = {field: getattr(args, field) for field in fields}
    snapshot.update(id='mcp-read', title='MCP read-only scope', symptoms='Read authorized incident evidence')
    return ServiceRegistry.from_environment().provider(snapshot, principal), principal


async def serve(server):
    from mcp.server.stdio import stdio_server
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main(argv=None):
    parser = argument_parser()
    args = parser.parse_args(argv)
    # 日志仅写入 stderr，stdout 专供 MCP JSON-RPC 使用。
    logging.basicConfig(level=logging.WARNING)
    try:
        provider, principal = build_provider(args, parser)
        server = create_server(provider, principal)
    except ModuleNotFoundError as exc:
        if exc.name and exc.name.split('.')[0] == 'mcp':
            parser.error('MCP SDK missing; install requirements-mcp.txt or it-incident-agent[mcp].')
        raise
    except HTTPException:
        parser.error('Local bearer identity unavailable or invalid; no observation requested.')
    except ProviderError as exc:
        parser.error('Scope unavailable: ' + exc.code)
    except (ServiceConfigurationError, ValidationError, ValueError, OSError):
        parser.error('Invalid service registration or time window; no observation requested.')
    try:
        asyncio.run(serve(server))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

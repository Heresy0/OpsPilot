import hashlib
import json
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from identity import Principal, observation_visible as visible
from runtime.context import ExecutionError, RunContext, activate
from evidence.contracts import (TOOL_ARGS, INVESTIGATION_TOOLS, KNOWLEDGE_TOOLS, SINGLE_TOOLS, Evidence,
                        ToolResult, ToolError, ReferenceOption, EvidenceRef)
from providers.errors import ProviderError
from pydantic import ValidationError
from tools.query_coverage import covering_empty, read_state


def reference_field_paths(payload, prefix=""):
    """列出实际有效载荷中的有限字段路径，字段和别名以原始数据为准。"""
    paths = []
    for key, value in payload.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            paths.extend(reference_field_paths(value, path))
        else:
            paths.append(path)
    return sorted(paths)[:40]


class ToolExecutor:
    """每次实际查询尝试计入一次预算，预扣预算前先校验所有边界。"""
    def __init__(self, provider, principal: Principal, scope, context: RunContext, role="investigation"):
        self.provider, self.principal, self.scope, self.context, self.role = provider, principal, scope, context, role
        self.seen = set()
        self.check_results = {}
        self.evidence = {}
        self.references = {}
        self.last_query_profile = {}

    def capabilities(self, *, generic=False):
        """只公开登记的能力名称和元数据，隐藏端点 URL 和查询模板。"""
        if not hasattr(self.provider, 'binding'):
            if generic:
                base = self.provider
                while hasattr(base, 'base'):
                    base = base.base
                data = getattr(base, '_data', {})
                definitions = {row['metric']: {key: row[key] for key in ('unit', 'aggregation') if key in row}
                               for row in data.get('metrics', [])
                               if row.get('service') == self.scope.service
                               and row.get('environment') == self.scope.environment
                               and visible(row, self.principal)}
                from providers.registry import public_capability
                categories = list(TOOL_ARGS['get_service_logs'].model_json_schema()['properties']['category']['enum'])
                return {'registered_metrics': {name: public_capability(item, metric=True)
                            for name, item in sorted(definitions.items())},
                        'registered_log_categories': categories,
                        'log_channels': {name: public_capability({}) for name in categories}}
            return {}
        config = self.provider.binding.observations
        if generic:
            from providers.registry import public_capability
            categories = sorted(config.get('log_queries', {})) if config.get('loki') else []
            return {'registered_metrics': {name: public_capability(item, metric=True)
                        for name, item in sorted(config.get('metrics', {}).items())}
                        if config.get('prometheus') else {},
                    'registered_log_categories': categories,
                    'log_channels': {name: public_capability(config.get('log_metadata', {}).get(name, {}))
                                     for name in categories}}
        return {'registered_metrics': {k: {'unit': v.get('unit', '')}
                    for k, v in config.get('metrics', {}).items()} if config.get('prometheus') else {},
                'registered_log_categories': sorted(config.get('log_queries', {}))
                    if config.get('loki') else []}

    def schemas(self, *, generic=False):
        """为当前角色生成工具说明、参数约束和已登记的可用选项。"""
        allowed = self.allowed_tools()
        descriptions = {
            "get_service_metrics": (
                "在工单时间窗口内查询与症状相关的指标和正常状态的对照指标。dependency_error_rate 衡量依赖故障，"
                "pool_usage 和 pool_wait 衡量应用连接压力，db_cpu 用于数据库对照，"
                "request_error_rate 和 request_latency 反映影响。请选择少量有用的指标。每个指标最多返回 60 个点，采样粒度为 1m 或 5m。"),
            "get_service_logs": (
                "查询一个日志类别。dependency 涵盖连通性、健康检查和超时，configuration 涵盖认证或配置失败，"
                "resource 涵盖获取连接池连接、负载和资源压力。仅在需要时指定 level 或 error_code，"
                "过严的过滤可能漏掉 WARN 或 INFO 对照记录。查空仅表示没有匹配的记录。工单时间窗口内最多返回 50 条。"),
            "get_recent_changes": (
                "查询工单时间窗口内已脱敏的变更记录，最多返回 10 条。category 可选 deployment、configuration 或 scaling，"
                "省略即可检查所有变更类型。发布时间本身不足以证明因果关系。"),
            "get_service_owner": "查询为工单服务或已授权的依赖别名登记的负责人。",
            "search_runbooks": "检索适用且有权读取的合成排障手册，最多返回 4 个片段。",
            "search_incidents": "检索可见、已确认、仍有效且版本适用的历史工单，最多返回 4 条。",
        }
        definitions = (self.provider.binding.observations.get('metrics', {}) if hasattr(self.provider, 'binding')
                       else {r['metric']: {} for r in self.provider.base._data['metrics']} if hasattr(self.provider, 'base')
                       else {r['metric']: {} for r in self.provider._data['metrics']} if hasattr(self.provider, '_data') else {})
        descriptions['get_service_metrics'] = ('在工单时间窗口内仅查询已登记的指标，每个指标最多返回 60 个点。'
            '可用指标和单位如下。' + json.dumps({k: v.get('unit', '') for k, v in definitions.items()})
            + '。请选择少量有用的指标。样本缺失不足以证明服务正常。')
        descriptions['search_runbooks'] = '检索已登记、适用且有权读取的排障手册，最多返回 4 个片段。'
        capabilities = self.capabilities(generic=generic)
        if capabilities:
            descriptions['get_service_logs'] = ('仅查询已登记的日志类别：'
                + json.dumps(capabilities['registered_log_categories'])
                + '。未登记表示渠道不可用，不能通过重试补齐；保留信息缺口。最多返回 50 条，通常省略 level。')
            descriptions['get_service_metrics'] += (' 采样间隔按完整证据容量自动调整；返回 granularity 为实际间隔，'
                'requested_granularity 为请求值。稀疏采样不能排除短暂故障，必要时缩小时间窗口。')
        schemas = [{"type": "function", "function": {"name": n, "description": descriptions[n],
                "parameters": TOOL_ARGS[n].model_json_schema()}} for n in sorted(allowed)]
        for schema in schemas:
            if (generic or self.role != 'single') and schema['function']['name'] in {
                    'get_service_metrics', 'get_service_logs', 'get_recent_changes'}:
                schema['function']['description'] += (
                    ' 查询目标为工单服务 ' + self.scope.service + '，环境为 ' + self.scope.environment
                    + '。日志可能记录该服务的依赖交互。远端服务自己的配置、发布历史和原始请求均超出查询范围。'
                    '请在结论中明确查询对象是工单服务。')
            if schema['function']['name'] == 'get_service_logs' and generic:
                schema['function']['description'] = (
                    '在工单服务和授权时间窗口内查询一个已登记的日志渠道。'
                    '可用渠道和字段说明如下。'
                    + json.dumps(capabilities.get('log_channels', {}), ensure_ascii=False)
                    + '。渠道名称只标识已登记的数据分区，含义未说明时应保留未知，不能据此推断因果。'
                    'level 和 error_code 仅精确匹配结构化字段，不搜索消息正文。通常先查看未经过滤的记录。'
                    '完整的查空结果只覆盖本次渠道、时间窗口和过滤条件。截断的结果不完整。'
                    '最多返回 50 条记录。远端依赖的内部状态超出查询范围。')
                schema['function']['parameters']['properties']['level']['description'] = (
                    '可选，精确匹配 level 字段。初步排查时建议省略，过滤可能漏掉其他级别的记录。')
                schema['function']['parameters']['properties']['error_code']['description'] = (
                    '可选，只精确匹配 error_code 字段，不搜索消息正文。优先使用在来源字段中实际看到的值。')
            elif schema['function']['name'] == 'get_service_logs' and self.role != 'single':
                schema['function']['description'] = (
                    '查询工单时间窗口内已登记的日志。category 按日志的产生位置分类，不能据此判断根因。'
                    'dependency 涵盖远程请求结果（HTTP 拒绝、认证、协议错误、超时），'
                    'configuration 涵盖本地配置及其加载和校验，resource 涵盖进程、容量和队列压力。'
                    '疑似配置故障也可能产生 dependency 日志。在确认实际的 level 或 error_code 字段值前，优先查询未经过滤的记录。'
                    '查空只覆盖所选类别和过滤条件，最多返回 50 条。查询目标为工单服务 '
                    + self.scope.service + '。依赖日志描述该服务与依赖的交互，远端服务的内部状态超出查询范围。')
                schema['function']['parameters']['properties']['error_code']['description'] = (
                    '精确匹配error_code，不搜索正文；未从来源字段确认时省略。受限查空后重新评估过滤。')
                # 模型应先查看实际来源字段，再提出精确过滤条件。
                # 这里只为当前角色列出已观测到的取值，公共工具校验仍兼容其他合法值。
                logs = [e.payload for e in self.evidence.values() if 'message' in e.payload]
                for field in ('level', 'error_code'):
                    values = sorted({row[field] for row in logs if row.get(field) is not None})
                    schema['function']['parameters']['properties'][field]['enum'] = [None, *values]
            if schema['function']['name'] == 'get_service_metrics':
                if generic:
                    schema['function']['description'] = (
                        '在工单服务的授权时间窗口内查询选定的已登记指标。'
                        '可用指标的元数据如下。'
                        + json.dumps(capabilities.get('registered_metrics', {}), ensure_ascii=False)
                        + '。指标含义不明时应保留未知，仅凭名称无法判断阈值、健康状态或原因。每个指标最多返回 60 个点。'
                        '采样可能按证据容量调整，响应会记录请求的粒度和实际粒度。样本缺失或稀疏不足以排除短暂事件。'
                        '在授权范围内缩小查询窗口，可能获得更有用的样本。')
                    schema['function']['parameters']['properties']['metrics']['description'] = (
                        '根据已提供的元数据，从登记的指标中选择少量相关指标。说明不明时应保留其诊断用途未知。')
                if capabilities:
                    schema['function']['parameters']['properties']['metrics']['items']['enum'] = sorted(capabilities['registered_metrics'])
                elif definitions and self.role != 'single':
                    schema['function']['parameters']['properties']['metrics']['items']['enum'] = sorted(definitions)
            if (schema['function']['name'] == 'get_service_logs' and capabilities
                    and capabilities['registered_log_categories']):
                schema['function']['parameters']['properties']['category']['enum'] = capabilities['registered_log_categories']
        return [schema for schema in schemas if not capabilities or not (
            schema['function']['name'] == 'get_service_metrics' and not capabilities['registered_metrics']
            or schema['function']['name'] == 'get_service_logs' and not capabilities['registered_log_categories'])]

    @staticmethod
    def rejected(code, retryable=False):
        return ToolResult(status="error", error=ToolError(code=code, retryable=retryable))

    def allowed_tools(self):
        return {"investigation": INVESTIGATION_TOOLS, "knowledge": KNOWLEDGE_TOOLS, "single": SINGLE_TOOLS}.get(self.role, ())

    def validate_args(self, name, raw_args):
        """为工具执行和只读返工提议校验参数，过程不查询数据或修改状态。"""
        allowed = self.allowed_tools()
        if name not in allowed or self.principal.role not in {"user", "operator"}:
            raise ExecutionError("TOOL_DENIED")
        if (self.scope.tenant_id, self.scope.user_id) != (self.principal.tenant_id, self.principal.user_id):
            raise ExecutionError("SCOPE_DENIED")
        try:
            # 工具协议传入 JSON 日期时间字符串，严格校验会拒绝数字或枚举的隐式类型转换。
            args = TOOL_ARGS[name].model_validate_json(json.dumps(raw_args))
            self.provider.authorize(self.principal, self.scope)
        except (ValidationError, TypeError, ValueError):
            raise ExecutionError("INVALID_ARGUMENTS") from None
        except ProviderError as exc:
            raise ExecutionError(exc.code) from None
        if hasattr(args, "start") and (args.start < self.scope.start or args.end > self.scope.end):
            raise ExecutionError("WINDOW_DENIED")
        if name == "get_service_owner" and args.alias not in {self.scope.service, *self.scope.allowed_dependencies}:
            raise ExecutionError("SERVICE_DENIED")
        if hasattr(self.provider, 'binding'):
            config = self.provider.binding.observations
            if name == 'get_service_logs':
                if not config.get('loki'):
                    raise ExecutionError('SOURCE_NOT_CONFIGURED')
                if args.category not in config.get('log_queries', {}):
                    raise ExecutionError('LOG_CATEGORY_NOT_REGISTERED')
            if name == 'get_service_metrics':
                if not config.get('prometheus'):
                    raise ExecutionError('SOURCE_NOT_CONFIGURED')
                if any(metric not in config.get('metrics', {}) for metric in args.metrics):
                    raise ExecutionError('METRIC_NOT_REGISTERED')
        return args

    def metric_point_limit(self, args):
        # 读取前按完整快照和 REF 目录计算采样量，包括模型消息中省略的内容。
        # 完整结果仍受 12,000 字符上限约束。
        config = self.provider.binding.observations['metrics']
        cost = 0
        for metric in args.metrics:
            definition = config[metric]
            row = {'id': '0' * 24, 'timestamp': args.end.isoformat(),
                'service': self.scope.service, 'environment': self.scope.environment,
                'data_version': self.provider.binding.version, 'metric': metric,
                'value': -1.7976931348623157e308, 'unit': definition['unit'],
                'aggregation': definition.get('aggregation', 'registered'),
                'granularity': '86400s', 'requested_granularity': args.granularity}
            cost += len(self.prepare_snapshot('get_service_metrics', row).model_dump_json()) + 1
        return max(1, min(60, (12000 - 256) // cost))

    def execute(self, name, raw_args):
        self.last_query_profile = {}
        try:
            args = self.validate_args(name, raw_args)
        except ExecutionError as exc:
            return self.rejected(exc.code)
        # 仅记录已校验的过滤条件和查询窗口，排除凭据、身份及自由文本。
        self.last_query_profile = {key: value for key, value in args.model_dump(mode="json").items()
                                   if key in {"metrics", "granularity", "category", "level", "error_code", "start", "end"}}
        signature = (name, args.model_dump_json())
        if signature in self.seen:
            return self.rejected("DUPLICATE_TOOL")
        self.seen.add(signature)
        empty = covering_empty(name, args.model_dump(mode='json'), self.check_results) if self.role != 'single' else None
        if empty:
            self.context.emit({'type': 'query_reused', 'role': self.role, 'name': name,
                'reason': 'complete_empty_superset', 'source_args': empty['args'],
                'requested_args': args.model_dump(mode='json')})
            # 以原始账本为准，复用查空结果不触发数据源读取，也不计为成功覆盖调查任务。
            return ToolResult(status='empty')
        result = self._query(name, args)
        # 结果账本由服务端维护。模型结束对话后，失败、查空和截断仍按原样记录。
        self.check_results[signature] = {'tool': name, 'args': args.model_dump(mode='json'),
            'status': result.status, 'truncated': result.truncated,
            'evidence_ids': [e.evidence_id for e in result.evidence],
            'error': result.error.code if result.error else None}
        self.check_results[signature]['read_state'] = read_state(self.check_results[signature])
        if name == 'get_service_metrics' and self.check_results[signature]['read_state'] == 'complete':
            missing = sorted(set(args.metrics) - {e.payload.get('metric') for e in result.evidence})
            if missing:
                self.check_results[signature].update(read_state='missing_samples', missing_metrics=missing)
        return result

    def _query(self, name, args):
        for attempt in range(2):
            try:
                journal = self.context.journal
                request = {'name': name, 'args': args.model_dump(mode='json'), 'attempt': attempt}
                with journal.operation('tool', request) if journal else nullcontext():
                    self.context.reserve("tool")
                    def read():
                        if name == 'get_service_metrics' and hasattr(self.provider, 'binding'):
                            return self.provider.query(name, args, self.scope,
                                max_metric_points=self.metric_point_limit(args))
                        return self.provider.query(name, args, self.scope)
                    with activate(self.context), self.context.span("tool", name):
                        rows, truncated = journal.response(read, kind='tool') if journal else read()
                if self.context.elapsed() >= self.context.limits.seconds - self.context.limits.reserve_seconds:
                    return self.rejected("BUDGET_EXCEEDED")
                items = []
                for row in rows:
                    # 序列化后的引用目录也计入大小，只有实际返回的记录才会登记。
                    item = self.prepare_snapshot(name, row)
                    candidate = ToolResult(status="ok", evidence=[*items, item], truncated=truncated,
                        sample_order="latest_first" if name == "get_service_metrics" else "source_order")
                    if len(candidate.model_dump_json()) > 12000:
                        truncated = True
                        break
                    truncated = truncated or row.get("content_truncated", False)
                    items.append(self.register_snapshot(item))
                result = ToolResult(status="ok" if items else "empty", evidence=items, truncated=truncated,
                    sample_order="latest_first" if name == "get_service_metrics" else "source_order")
                return result
            except ExecutionError as exc:
                return self.rejected(exc.code)
            except ProviderError as exc:
                if attempt == 0 and exc.retryable and exc.code in {"TIMEOUT", "RATE_LIMIT", "NETWORK_ERROR"}:
                    self.context.emit({"type": "retry", "provider": "incident_fixture", "name": name})
                    continue
                return self.rejected(exc.code)
            except Exception as exc:
                from storage.recovery import RecoveryInterrupted
                if isinstance(exc, RecoveryInterrupted):
                    raise
                return self.rejected("PROVIDER_UNAVAILABLE")
        return self.rejected("PROVIDER_UNAVAILABLE")

    def prepare_snapshot(self, name, row):
        encoded = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        locator = f"{name}/{row['id']}"
        eid = "EV_" + hashlib.sha256(f"{self.provider.name}/{locator}/{digest}".encode()).hexdigest()[:24]
        if eid in self.evidence:
            return self.evidence[eid].model_copy(deep=True)
        observed = datetime.fromisoformat(row["timestamp"])
        paths = reference_field_paths(row)
        return Evidence(evidence_id=eid,
                kind="runbook" if name == "search_runbooks" else "past_incident" if name == "search_incidents" else "observation",
                provider=self.provider.name, service=row["service"], environment=row["environment"],
                observed_from=observed, observed_to=observed,
                retrieved_at=(self.context.journal.tool_timestamp if self.context.journal is not None
                              and self.context.journal.tool_timestamp else datetime.now(timezone.utc)),
                payload=row, excerpt=encoded, locator=locator, data_version=row["data_version"], hash=digest,
                allowed_field_paths=paths, reference_options=[ReferenceOption(
                    reference_id="REF_" + hashlib.sha256(f"{eid}/{path}".encode()).hexdigest()[:24],
                    field_path=path) for path in paths])

    def register_snapshot(self, item):
        if item.evidence_id not in self.evidence:
            self.evidence[item.evidence_id] = item.model_copy(deep=True)
            for option in item.reference_options:
                value = item.payload
                for part in option.field_path.split("."):
                    value = value[part]
                # 提取实际序列化的字段片段，保留转义和 JSON 类型。
                quote = json.dumps({option.field_path.split(".")[-1]: value}, ensure_ascii=False,
                                   sort_keys=True, separators=(",", ":"))[1:-1][:1000]
                if quote not in item.excerpt:
                    raise ValueError("invalid server reference fragment")
                self.references[option.reference_id] = EvidenceRef(evidence_id=item.evidence_id,
                    field_path=option.field_path, value=value, unit=item.payload.get("unit", ""),
                    observed_at=item.observed_from, data_version=item.data_version, quote=quote)
        # 返回深拷贝，防止调用方修改嵌套数据时影响原始快照。
        return self.evidence[item.evidence_id].model_copy(deep=True)

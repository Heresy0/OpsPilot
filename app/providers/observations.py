"""在授权范围内读取指标、日志、变更、手册和就绪状态。"""
import hashlib
import json
import math
import re
import unicodedata
from datetime import datetime, timezone
from urllib.parse import urlsplit

from pydantic import ValidationError

from providers.errors import ProviderError
from providers.http_client import read_probe, request_json
from providers.logs import LogMapping
from providers.redaction import safe_text


CHANGE_LIMIT = 10
DEPLOYMENT_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}')
DEPLOYMENT_TIME = re.compile(
    r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
    r'(?:\.([0-9]{1,9}))?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])')


def _probe_readiness(base, path, transport):
    http_status, body, error = read_probe(base, path, transport)
    dependencies = {key: body[key] if body.get(key) in ('up', 'down') else 'unverified'
                    for key in ('database', 'redis', 'milvus')}
    has_down = 'down' in dependencies.values()
    if http_status is None:
        status, reason = 'connection_failed', error
    elif has_down and (200 <= http_status < 300 or http_status == 503):
        status, reason = 'dependency_error', 'DEPENDENCY_DOWN'
    elif not 200 <= http_status < 300:
        status, reason = 'http_error', 'HTTP_STATUS'
    elif error or 'unverified' in dependencies.values() or body.get('status') != 'ok':
        status, reason = 'unverified', error or 'READINESS_FIELDS_UNVERIFIED'
    else:
        status, reason = 'passed', None
    return {'http_status': http_status, 'status': status, 'reason': reason, 'dependencies': dependencies}


def _deployment_time(text, start, end):
    match = DEPLOYMENT_TIME.fullmatch(text) if isinstance(text, str) else None
    if match is None:
        raise ProviderError('PROVIDER_FORMAT_INVALID')
    try:
        moment = datetime.fromisoformat(text).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ProviderError('PROVIDER_FORMAT_INVALID') from None
    # Python datetime rounds down nanoseconds, so check the remainder at the upper bound.
    remainder = (match[1] or '')[6:]
    if not start <= moment <= end or moment == end and remainder.strip('0'):
        raise ProviderError('PROVIDER_FORMAT_INVALID')
    return moment.isoformat()


def _deployment_url(value):
    if (not isinstance(value, str) or len(value) > 512 or any(c in value for c in '?#\\')
            or any(c.isspace() or not c.isprintable() for c in value)):
        raise ProviderError('PROVIDER_FORMAT_INVALID')
    try:
        parsed = urlsplit(value)
        parsed.port
    except ValueError:
        raise ProviderError('PROVIDER_FORMAT_INVALID') from None
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None:
        raise ProviderError('PROVIDER_FORMAT_INVALID')
    return value


def _availability_samples(points, limit, trigger):
    """保留告警附近的失败和后续状态。采样预算不足时优先失败，不能只返回正常值。"""
    if len(points) <= limit:
        return points
    failures = [i for i, (_, value) in enumerate(points) if value == 0]
    if not failures:
        return points[-limit:]
    nearest = min(failures, key=lambda i: abs(points[i][0] - trigger))
    keep = {nearest}
    if limit > 1:
        keep.add(len(points)-1)
    if len(keep) < limit:
        recovered = next((i for i in range(nearest+1, len(points)) if points[i][1] == 1), None)
        if recovered is not None:
            keep.add(recovered)
    for i in reversed(range(len(points))):
        if len(keep) >= limit:
            break
        keep.add(i)
    return [points[i] for i in sorted(keep)]


class HTTPObservationProvider:
    name = 'registered_prometheus_loki'

    def __init__(self, binding, ticket, principal, *, transport=None, occurred_at=None):
        if isinstance(occurred_at, str):
            occurred_at = datetime.fromisoformat(occurred_at)
        self.trigger = occurred_at.timestamp() if occurred_at else None
        self.binding, self._ticket, self.principal, self.transport = binding, ticket, principal, transport
        try:
            self.log_mapping = LogMapping.model_validate(binding.observations.get('log_mapping', {}))
        except ValidationError:
            raise ProviderError('LOG_MAPPING_INVALID') from None

    def ticket(self):
        return self._ticket.model_copy(deep=True)

    def authorize(self, principal, scope):
        if principal != self.principal or scope != self._ticket.scope:
            raise ProviderError('SCOPE_DENIED')

    def _read(self, source, path, params):
        config = self.binding.observations.get(source)
        if not config:
            raise ProviderError('SOURCE_NOT_CONFIGURED')
        return request_json(config['url'], 'GET', path, params=params,
                            authorization_env=config.get('authorization_env'), transport=self.transport)

    def check_readiness(self, path, scope):
        self.authorize(self.principal, scope)
        config = self.binding.observations.get('readiness') or {}
        workspace = next((row for row in config.get('workspaces', ()) if row['path'] == path), None)
        if workspace is None:
            raise ProviderError('READINESS_PATH_NOT_REGISTERED')
        report = {'workspace': path.removesuffix('health/ready'), 'path': path,
                  **_probe_readiness(config['url'], path, self.transport)}
        if source := workspace.get('work_order_source'):
            report['work_order_source'] = {'name': source, 'status': 'unverified',
                                           'reason': 'AUTHORIZED_PROBE_NOT_CONFIGURED'}
        return report

    def _row(self, timestamp, **fields):
        payload = {'timestamp': timestamp, 'service': self.binding.service,
                   'environment': self.binding.environment, 'data_version': self.binding.version, **fields}
        payload['id'] = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:24]
        return payload

    def _deployment_changes(self, config, args, scope):
        if not config.get('authorization_env'):
            raise ProviderError('PROVIDER_AUTH_MISSING')
        body = request_json(config['url'], 'GET', '/internal/v1/deployments', params={
            'service': scope.service, 'environment': scope.environment,
            'start': args.start.isoformat(), 'end': args.end.isoformat(),
        }, bearer_env=config['authorization_env'], transport=self.transport)
        records = body.get('items') if isinstance(body, dict) else None
        if not isinstance(records, list) or len(records) > CHANGE_LIMIT:
            raise ProviderError('PROVIDER_FORMAT_INVALID')
        rows, seen = [], set()
        for record in records:
            if (not isinstance(record, dict) or record.get('service') != scope.service
                    or record.get('environment') != scope.environment):
                raise ProviderError('PROVIDER_FORMAT_INVALID')
            deployment_id, version = record.get('deployment_id'), record.get('version')
            if not isinstance(deployment_id, str) or not DEPLOYMENT_ID.fullmatch(deployment_id) or deployment_id in seen:
                raise ProviderError('PROVIDER_FORMAT_INVALID')
            if (not isinstance(version, str) or not 1 <= len(version) <= 40 or version.strip() != version
                    or any(unicodedata.category(c) in {'Cc', 'Cs'} for c in version)):
                raise ProviderError('PROVIDER_FORMAT_INVALID')
            seen.add(deployment_id)
            timestamp = _deployment_time(record.get('occurred_at'), args.start, args.end)
            version = safe_text(version)
            source_url = _deployment_url(record.get('url'))
            rows.append(self._row(timestamp, category='deployment', source_type='cicd_deployment',
                deployment_id=deployment_id, deployment_version=version, source_url=source_url,
                summary=f'CI/CD 发布记录，版本 {version}，记录 {deployment_id}'))
        # A full page might conceal older events, even though the endpoint does not paginate.
        return rows, len(records) == CHANGE_LIMIT

    def query(self, name, args, scope, *, max_metric_points=60):
        self.authorize(self.principal, scope)
        if hasattr(args, 'start') and (args.start < scope.start or args.end > scope.end):
            raise ProviderError('WINDOW_DENIED')
        if hasattr(args, 'start'):
            now = datetime.now(timezone.utc)
            if args.start >= now:
                return [], False
            if args.end > now:
                args = args.model_copy(update={'end': now})
        if name == 'get_service_metrics':
            definitions = self.binding.observations.get('metrics', {})
            if any(metric not in definitions for metric in args.metrics):
                raise ProviderError('METRIC_NOT_REGISTERED')
            rows, truncated = [], False
            point_limit = max(1, min(60, max_metric_points))
            requested_step = 60 if args.granularity == '1m' else 300
            # Prometheus 以毫秒精度解析范围端点。将边界向内取整，
            # 并以结束时间为锚点划分采样网格，确保最新观测仍在范围内。
            lower = math.ceil(args.start.timestamp() * 1000) / 1000
            query_end = math.floor(args.end.timestamp() * 1000) / 1000
            if lower > query_end:
                return [], False
            duration = query_end - lower
            for metric in args.metrics:
                definition = definitions[metric]
                availability = metric.endswith('_up') and definition['unit'] == 'boolean'
                if availability:
                    # 同一次区间读取，按抓取周期采样，最多检查 240 点。证据仍服从原上限。
                    step = max(15, math.ceil(duration / 239))
                    intervals = int(duration // step)
                else:
                    step = max(requested_step, int(duration / max(1, point_limit - 1)))
                    intervals = min(point_limit - 1, int(duration // step))
                query_start = query_end - intervals * step
                data = self._read('prometheus', '/api/v1/query_range', {
                    'query': definition['query'], 'start': query_start, 'end': query_end,
                    'step': step})
                if data.get('status') != 'success' or data.get('data', {}).get('resultType') != 'matrix':
                    raise ProviderError('PROVIDER_FORMAT_INVALID')
                series = data['data']['result']
                # 登记的查询必须聚合为一条服务时间序列，避免混合不同标签的数据。
                if len(series) > 1:
                    raise ProviderError('METRIC_QUERY_NOT_AGGREGATED')
                points = series[0]['values'] if series else []
                if definition.get('freshness_query') and points:
                    fresh = self._read('prometheus', '/api/v1/query', {
                        'query': definition['freshness_query'], 'time': query_end})
                    vector = fresh.get('data') if isinstance(fresh, dict) else None
                    if (not isinstance(vector, dict) or fresh.get('status') != 'success'
                            or vector.get('resultType') != 'vector'):
                        raise ProviderError('METRIC_FRESHNESS_UNKNOWN')
                    samples = vector.get('result')
                    if not isinstance(samples, list) or len(samples) != 1:
                        raise ProviderError('METRIC_FRESHNESS_UNKNOWN')
                    try:
                        evaluated, age = samples[0]['value']
                        lag = float(age)
                        if not math.isfinite(float(evaluated)) or abs(float(evaluated) - query_end) > 60:
                            raise ProviderError('METRIC_SAMPLE_STALE')
                    except (KeyError, IndexError, TypeError, ValueError):
                        raise ProviderError('METRIC_FRESHNESS_UNKNOWN') from None
                    if not 0 <= lag <= 120:
                        raise ProviderError('METRIC_SAMPLE_STALE')
                truncated |= len(points) > point_limit
                if availability:
                    points = [(float(t), float(v)) for t, v in points
                              if lower <= float(t) <= query_end and float(v) in (0, 1)]
                    trigger = self.trigger if self.trigger is not None and lower <= self.trigger <= query_end else query_end
                    truncated |= (len(points) < max(2, intervals+1) or step > requested_step
                                  or not any(abs(t-trigger) <= step for t, _ in points))
                    points = _availability_samples(points, point_limit, trigger)
                for stamp, value in points[-point_limit:]:
                    moment = datetime.fromtimestamp(float(stamp), timezone.utc)
                    number = float(value)
                    if args.start <= moment <= args.end and math.isfinite(number):
                        rows.append(self._row(moment.isoformat(), metric=metric, value=number,
                            unit=definition['unit'], aggregation=definition.get('aggregation', 'registered'),
                            granularity=args.granularity if step == requested_step else f'{step}s',
                            requested_granularity=args.granularity))
            return sorted(rows, key=lambda row: row['timestamp'], reverse=True), truncated
        if name == 'get_service_logs':
            self.last_log_stats = {}
            expression = self.binding.observations.get('log_queries', {}).get(args.category)
            if not expression:
                raise ProviderError('LOG_CATEGORY_NOT_REGISTERED')
            data = self._read('loki', '/loki/api/v1/query_range', {'query': expression,
                'start': int(args.start.timestamp() * 1e9), 'end': int(args.end.timestamp() * 1e9),
                'limit': 51, 'direction': 'forward'})
            if data.get('status') != 'success' or data.get('data', {}).get('resultType') != 'streams':
                raise ProviderError('PROVIDER_FORMAT_INVALID')
            rows = []
            count = 0
            unusable = filtered = 0
            for stream in data['data']['result']:
                for stamp, line in stream['values']:
                    count += 1
                    moment = datetime.fromtimestamp(int(stamp) / 1e9, timezone.utc)
                    if not args.start <= moment <= args.end:
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        record = {'message': line}
                    normalized = self.log_mapping.normalize(record)
                    if normalized is None:
                        unusable += 1
                        continue
                    message, level, code = normalized
                    if args.level and level != args.level or args.error_code and code != args.error_code:
                        filtered += 1
                        continue
                    rows.append(self._row(moment.isoformat(), category=args.category, level=level,
                        error_code=code, message=safe_text(message), content_truncated=len(message) > 1800))
            rows.sort(key=lambda row: (row['timestamp'], row['id']))
            self.last_log_stats = {'source_rows': count, 'unusable_rows': unusable,
                                   'filtered_rows': filtered, 'retained_rows': min(len(rows), 50)}
            return rows[:50], count >= 51 or len(rows) > 50
        # 仅读取运维人员维护的少量元数据，避免使用模型提供的路径或知识库凭据。
        if name == 'search_runbooks' and self.binding.observations.get('runbook_rag'):
            from knowledge.retrieval import search_runbooks
            return search_runbooks(self.binding, scope, args, transport=self.transport)
        key = {'get_recent_changes': 'changes', 'get_service_owner': 'owners',
               'search_runbooks': 'runbooks', 'search_incidents': 'incidents'}.get(name)
        if key is None:
            raise ProviderError('TOOL_DENIED')
        deployment_config = (self.binding.observations.get('deployments')
                             if key == 'changes' and args.category in {None, 'deployment'} else None)
        if key not in self.binding.observations and deployment_config is None:
            raise ProviderError('SOURCE_NOT_CONFIGURED')
        rows = []
        for item in self.binding.observations.get(key, []):
            services = {scope.service, *scope.allowed_dependencies} if key == 'owners' else {scope.service}
            if item.get('service', scope.service) not in services or item.get('environment', scope.environment) != scope.environment:
                continue
            if name == 'get_service_owner' and args.alias not in item.get('aliases', []):
                continue
            if hasattr(args, 'start') and not args.start <= datetime.fromisoformat(item['timestamp']) <= args.end:
                continue
            if name == 'get_recent_changes' and args.category and item.get('category') != args.category:
                continue
            if key in {'runbooks', 'incidents'}:
                if scope.service_version not in item.get('versions', []):
                    continue
                query = args.query if key == 'runbooks' else args.symptoms
                if not set(re.findall(r'\w+', query.casefold())).intersection(re.findall(r'\w+', item.get('text', '').casefold())):
                    continue
                if key == 'runbooks' and args.category and item.get('category') != args.category:
                    continue
                if key == 'incidents' and (not item.get('confirmed') or item.get('validity') != 'active'
                    or args.version and args.version != scope.service_version
                    or args.error_code and args.error_code not in item.get('error_codes', [])):
                    continue
            allowed = {'team', 'aliases', 'escalation', 'category', 'summary', 'text', 'versions',
                       'updated_at', 'confirmed_at', 'confirmed', 'resolution', 'validity'}
            fields = {key: value for key, value in item.items() if key in allowed}
            if key == 'owners':
                fields['service'] = item.get('service', scope.service)
            for field in ('summary', 'text', 'resolution', 'escalation'):
                if field in fields:
                    fields[field] = safe_text(fields[field])
            rows.append(self._row(item['timestamp'], **fields))
        truncated = False
        if deployment_config is not None:
            live, truncated = self._deployment_changes(deployment_config, args, scope)
            rows = sorted([*live, *rows], key=lambda row: datetime.fromisoformat(row['timestamp']), reverse=True)
        cap = 1 if key == 'owners' else CHANGE_LIMIT if key == 'changes' else 4
        return rows[:cap], truncated or len(rows) > cap

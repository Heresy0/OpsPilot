"""离线检查服务登记配置，诊断信息仅包含字段路径，避免暴露输入值。"""
from datetime import datetime
import json
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from evidence.contracts import Metric
from providers.errors import ProviderError
from providers.http_client import validate_endpoint
from providers.logs import LogMapping
from knowledge.configuration import RunbookRAGConfig


def nonblank(value):
    if not value.strip():
        raise ValueError('NONBLANK_REQUIRED')
    return value


Name = Annotated[str, Field(min_length=1, max_length=80), AfterValidator(nonblank)]
Query = Annotated[str, Field(min_length=1, max_length=8000), AfterValidator(nonblank)]
Description = Annotated[str, Field(min_length=1, max_length=600), AfterValidator(nonblank)]
EnvName = Annotated[str, Field(pattern=r'^[A-Za-z_][A-Za-z0-9_]{0,79}$')]
TargetName = Annotated[str, Field(min_length=1, max_length=80, pattern=r'^[A-Za-z0-9_-]+$')]
ReadinessPath = Annotated[str, Field(max_length=180, pattern=r'^/(?:[A-Za-z0-9_-]+/)*health/ready$')]


class ConfigModel(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)


class Origin(ConfigModel):
    url: Query

    @field_validator('url')
    @classmethod
    def valid_endpoint(cls, value):
        try:
            validate_endpoint(value)
        except ProviderError as exc:
            raise ValueError(exc.code) from None
        return value


class Endpoint(Origin):
    authorization_env: EnvName | None = None


class DeploymentEndpoint(Endpoint):
    authorization_env: EnvName


class AlertEndpoint(Origin):
    authorization_env: EnvName
    retry_env: EnvName | None = None
    source: TargetName
    owner: TargetName


class ReadinessWorkspace(ConfigModel):
    path: ReadinessPath
    work_order_source: Name | None = None


class Readiness(Origin):
    workspaces: list[ReadinessWorkspace] = Field(min_length=1, max_length=8)

    @model_validator(mode='after')
    def distinct_workspaces(self):
        if len({workspace.path for workspace in self.workspaces}) != len(self.workspaces):
            raise ValueError('DUPLICATE_READINESS_PATH')
        return self


class MetricDefinition(ConfigModel):
    query: Query
    unit: Name
    aggregation: Name = 'registered'
    freshness_query: Query | None = None
    description: Description | None = None
    observed_object: Name | None = None
    kind: Literal['gauge', 'counter', 'rate', 'histogram', 'summary', 'unknown'] | None = None
    sampling: Description | None = None
    source: Name | None = None
    version: Name | None = None
    limitations: Description | None = None


class LogDescription(ConfigModel):
    description: Description | None = None
    observed_object: Name | None = None
    fields: dict[Name, Description] = Field(default_factory=dict, max_length=16)
    source: Name | None = None
    version: Name | None = None
    limitations: Description | None = None


class Observations(ConfigModel):
    prometheus: Endpoint | None = None
    loki: Endpoint | None = None
    deployments: DeploymentEndpoint | None = None
    alerts: AlertEndpoint | None = None
    readiness: Readiness | None = None
    metrics: dict[Metric, MetricDefinition] = Field(default_factory=dict)
    log_queries: dict[Literal['resource', 'dependency', 'configuration'], Query] = Field(default_factory=dict)
    log_metadata: dict[Literal['resource', 'dependency', 'configuration'], LogDescription] = Field(default_factory=dict)
    log_mapping: LogMapping = Field(default_factory=LogMapping)
    changes: list[dict[str, Any]] = Field(default_factory=list)
    owners: list[dict[str, Any]] = Field(default_factory=list)
    runbooks: list[dict[str, Any]] = Field(default_factory=list)
    runbook_rag: RunbookRAGConfig | None = None
    incidents: list[dict[str, Any]] = Field(default_factory=list)


class ServiceConfig(ConfigModel):
    tenant_id: Name
    users: list[Name] = Field(min_length=1)
    service: Name
    environment: Literal['staging', 'production']
    version: Annotated[str, Field(min_length=1, max_length=40), AfterValidator(nonblank)]
    dependencies: list[Name] = Field(default_factory=list)
    observations: Observations = Field(default_factory=Observations)

    @model_validator(mode='after')
    def distinct_users(self):
        if len(self.users) != len(set(self.users)):
            raise ValueError('DUPLICATE_USERS')
        if self.observations.alerts and self.observations.alerts.owner not in self.users:
            raise ValueError('ALERT_OWNER_NOT_REGISTERED')
        return self


class ServicesDocument(ConfigModel):
    services: list[Any]


MESSAGES = {
    'ALERT_OWNER_NOT_REGISTERED': '告警归属人必须在该服务允许访问的用户中。',
    'NONBLANK_REQUIRED': '必须填写非空文本。',
    'DUPLICATE_USERS': '允许访问的用户列表不能重复。',
    'DUPLICATE_READINESS_PATH': '同一服务的就绪探测路径不能重复。',
    'ENDPOINT_INVALID': '必须填写HTTP(S)基础地址，不能包含内嵌凭据、路径、查询或片段。',
    'ENDPOINT_TLS_REQUIRED': '非本机地址必须使用HTTPS。',
    'missing': '必填字段缺失。', 'extra_forbidden': '包含不支持的字段，请按登记模板填写。',
    'literal_error': '枚举值不受支持，请使用当前登记模板中的选项。',
    'string_pattern_mismatch': '字段格式不符合登记或工具范围规则。',
}
SCHEMA_FIELDS = set().union(*(set(model.model_fields) for model in (
    Endpoint, AlertEndpoint, Readiness, ReadinessWorkspace, MetricDefinition, LogDescription, Observations,
    ServiceConfig, ServicesDocument, LogMapping, RunbookRAGConfig)))


def issue(path, code, message, level='error'):
    return {'path': path, 'code': code, 'message': message, 'level': level}


class ServiceConfigurationError(ValueError):
    def __init__(self, issues):
        self.issues = issues
        super().__init__('服务登记配置无效；配置值不会输出。\n' + '\n'.join(
            f"- {item['path']}: {item['message']}" for item in issues))


def read_configuration(path):
    def pairs(rows):
        result = {}
        for key, value in rows:
            if key in result:
                raise ValueError('DUPLICATE_JSON_FIELD')
            result[key] = value
        return result
    def reject_constant(_):
        raise ValueError('NONFINITE_JSON_NUMBER')
    try:
        with Path(path).open('rb') as handle:
            raw = handle.read(1_000_001)
        if len(raw) > 1_000_000:
            raise ServiceConfigurationError([issue('$', 'CONFIG_TOO_LARGE', '配置文件不得超过1MB。')])
        return json.loads(raw.decode('utf-8-sig'), object_pairs_hook=pairs, parse_constant=reject_constant)
    except ServiceConfigurationError:
        raise
    except OSError:
        raise ServiceConfigurationError([issue('$', 'CONFIG_UNREADABLE', '配置文件不存在或不可读取。')]) from None
    except (ValueError, UnicodeError, RecursionError):
        raise ServiceConfigurationError([issue('$', 'CONFIG_JSON_INVALID',
            '须使用UTF-8 JSON；检查语法、重复字段或非有限数值，原文不会输出。')]) from None


def safe_location(location, data):
    """用字典键的顺序编号表示位置，避免泄露被误填为键的敏感信息。"""
    path, current, dynamic = '$', data, False
    for part in location:
        if part == '[key]':
            path += '.key'
            continue
        if isinstance(part, int):
            path += f'[{part}]'
            current = current[part] if isinstance(current, list) and part < len(current) else None
        else:
            if dynamic or part not in SCHEMA_FIELDS:
                index = list(current).index(part) if isinstance(current, dict) and part in current else 0
                path += f'[{index}]' if dynamic else f'.extra_fields[{index}]'
            else:
                path += '.' + part
            current = current.get(part) if isinstance(current, dict) else None
        dynamic = part in {'metrics', 'log_queries', 'log_metadata', 'fields'}
    return path


def schema_issues(error, data, prefix=()):
    results = []
    for item in error.errors(include_input=False, include_url=False):
        code = item['type']
        custom = str(item.get('ctx', {}).get('error', ''))
        if custom in MESSAGES:
            code = custom
        results.append(issue(safe_location((*prefix, *item['loc']), data), code,
            MESSAGES.get(code, '字段类型、范围或配置规则无效，请按模板填写。')))
    return results


def validate_configuration(data):
    try:
        document = ServicesDocument.model_validate(data)
    except ValidationError as exc:
        return schema_issues(exc, data)
    results, seen = [], set()
    alert_scopes = set()
    if not document.services:
        results.append(issue('$.services', 'NO_SERVICES', '没有登记服务，真实服务列表将为空。', 'warning'))
    for index, raw in enumerate(document.services):
        base = f'$.services[{index}]'
        if isinstance(raw, dict) and 'repairs' in raw:
            # 兼容旧模板的空字段，拒绝静默忽略仍配置了写入目标的服务。
            if raw['repairs'] != {}:
                results.append(issue(base + '.repairs', 'REPAIR_TARGETS_REMOVED',
                                     '平台仅支持只读诊断，请移除旧的 repairs 配置。'))
            raw = {key: value for key, value in raw.items() if key != 'repairs'}
        try:
            row = ServiceConfig.model_validate(raw)
        except ValidationError as exc:
            results.extend(schema_issues(exc, data, ('services', index)))
            continue
        key = (row.tenant_id, row.service, row.environment)
        if key in seen:
            results.append(issue(base, 'DUPLICATE_SERVICE', '同一租户、服务和环境只能登记一次。'))
        seen.add(key)
        observations = row.observations
        if observations.alerts:
            scope = (observations.alerts.source, row.service, row.environment)
            if scope in alert_scopes:
                results.append(issue(base + '.observations.alerts', 'DUPLICATE_ALERT_SCOPE',
                                     '同一告警来源、服务和环境只能登记一个归属。'))
            alert_scopes.add(scope)
        for source, definitions in (('prometheus', observations.metrics), ('loki', observations.log_queries)):
            if definitions and getattr(observations, source) is None:
                results.append(issue(base + '.observations.' + source, 'SOURCE_REQUIRED', '登记了查询但没有对应观测地址。'))
        for name in ('metrics', 'log_queries', 'owners', 'runbooks'):
            if name == 'runbooks' and observations.runbook_rag is not None:
                continue
            if not getattr(observations, name):
                results.append(issue(base + '.observations.' + name, 'CHANNEL_EMPTY',
                    '该渠道未登记内容；取证或检索可能返回信息缺口。', 'warning'))
        for name in ('changes', 'owners', 'runbooks', 'incidents'):
            for number, record in enumerate(getattr(observations, name)):
                path = base + f'.observations.{name}[{number}]'
                try:
                    stamp = datetime.fromisoformat(record['timestamp'])
                    if stamp.tzinfo is None:
                        raise ValueError()
                except (KeyError, ValueError, TypeError):
                    results.append(issue(path + '.timestamp', 'TIMESTAMP_REQUIRED', '须提供带时区的ISO时间文本。'))
                required = {'owners': ('team',), 'changes': ('summary',),
                            'runbooks': ('text',), 'incidents': ('text', 'resolution')}.get(name, ())
                for field in required:
                    if not isinstance(record.get(field), str) or not record[field].strip():
                        results.append(issue(path + '.' + field, 'TEXT_REQUIRED', '须填写非空文本。'))
                for field in ({'owners': ('aliases',), 'runbooks': ('versions',), 'incidents': ('versions',)}.get(name, ())):
                    value = record.get(field)
                    if not isinstance(value, list) or not value or any(not isinstance(v, str) or not v.strip() for v in value):
                        results.append(issue(path + '.' + field, 'LIST_REQUIRED', '须填写非空文本列表。'))
    return results

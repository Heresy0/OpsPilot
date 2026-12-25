"""服务接入配置由服务端维护，凭据和端点由登记配置确定。"""
import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from evidence.contracts import Ticket
from providers.errors import ProviderError


def public_capability(definition, *, metric=False):
    """仅公开白名单内的有限元数据，保护源查询和端点。"""
    from providers.redaction import safe_text
    fields = {'description', 'observed_object', 'source', 'version', 'limitations'}
    if metric:
        fields |= {'unit', 'aggregation', 'kind', 'sampling'}
    result = {key: safe_text(value, max_chars=600) for key, value in definition.items()
              if key in fields and isinstance(value, str)}
    result.setdefault('description', 'unknown')
    if not metric:
        result['fields'] = {safe_text(key, max_chars=80): safe_text(value, max_chars=600)
                            for key, value in list(definition.get('fields', {}).items())[:16]
                            if isinstance(key, str) and isinstance(value, str)}
    return result


class ObservationProvider(Protocol):
    name: str
    binding: 'ServiceBinding'
    def ticket(self): ...
    def authorize(self, principal, scope): ...
    def query(self, name, args, scope, *, max_metric_points=60): ...


@dataclass(frozen=True)
class ServiceBinding:
    tenant_id: str
    users: tuple[str, ...]
    service: str
    environment: str
    version: str
    dependencies: tuple[str, ...] = ()
    observations: dict = field(default_factory=dict, repr=False)

    def alert_endpoint(self, principal):
        endpoint = self.observations.get('alerts')
        if (endpoint and principal.role == 'operator' and principal.tenant_id == self.tenant_id
                and principal.user_id in self.users and principal.user_id == endpoint['owner']):
            return endpoint
        return None

    @property
    def fingerprint(self):
        # 旧版只读登记也把空 repairs 参与哈希，保持服务绑定和队列授权指纹稳定。
        data = {**self.__dict__, 'repairs': {}}
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


class ServiceRegistry:
    def __init__(self, bindings=(), provider_factory=None):
        from copy import deepcopy
        self._bindings = deepcopy(tuple(bindings))
        self.provider_factory = provider_factory
        keys = [(b.tenant_id, b.service, b.environment) for b in self._bindings]
        if len(keys) != len(set(keys)):
            raise ValueError('duplicate service binding')

    def catalog(self, principal):
        return [{'service': binding.service, 'environment': binding.environment, 'service_version': binding.version,
                 **({'alerts_enabled': True} if binding.alert_endpoint(principal) else {}),
                 'allowed_dependencies': list(binding.dependencies),
                 'metrics': [{'name': name, **public_capability(item, metric=True)}
                             for name, item in binding.observations.get('metrics', {}).items()]}
                for binding in self._bindings if binding.tenant_id == principal.tenant_id and principal.user_id in binding.users]

    def alert_endpoint(self, service, environment, principal):
        for binding in self._bindings:
            if (binding.tenant_id, binding.service, binding.environment) == (principal.tenant_id, service, environment):
                return binding.alert_endpoint(principal)
        return None

    def resolve(self, snapshot, principal):
        from copy import deepcopy
        for binding in self._bindings:
            if (binding.tenant_id, binding.service, binding.environment, binding.version) == (
                    principal.tenant_id, snapshot['service'], snapshot['environment'], snapshot['service_version']):
                if principal.user_id in binding.users:
                    return deepcopy(binding)
        raise ProviderError('SERVICE_NOT_REGISTERED')

    def ticket(self, snapshot, principal):
        binding = self.resolve(snapshot, principal)
        return Ticket.model_validate({
            'incident_id': snapshot['id'], 'title': snapshot['title'], 'symptoms': snapshot['symptoms'],
            'purpose': snapshot.get('purpose', 'diagnosis'),
            'scope': {'tenant_id': principal.tenant_id, 'user_id': principal.user_id,
                      'service': binding.service, 'environment': binding.environment,
                      'service_version': binding.version, 'allowed_dependencies': binding.dependencies,
                      'start': datetime.fromisoformat(snapshot['start']),
                      'end': datetime.fromisoformat(snapshot['end'])}})

    def provider(self, snapshot, principal):
        from providers.observations import HTTPObservationProvider
        args = self.resolve(snapshot, principal), self.ticket(snapshot, principal), principal
        if self.provider_factory:
            return self.provider_factory(*args)
        return HTTPObservationProvider(*args, occurred_at=snapshot.get('occurred_at'))

    @classmethod
    def from_file(cls, path):
        from providers.configuration import read_configuration, validate_configuration, ServiceConfigurationError
        data = read_configuration(path)
        issues = validate_configuration(data)
        errors = [issue for issue in issues if issue['level'] == 'error']
        if errors:
            raise ServiceConfigurationError(errors)
        bindings = []
        # 校验时保留存储值的原貌，确保现有服务绑定的指纹稳定。
        for row in data['services']:
            row = dict(row)
            row.pop('repairs', None)
            for key in ('users', 'dependencies'):
                row[key] = tuple(row.get(key, ()))
            bindings.append(ServiceBinding(**row))
        return cls(bindings)

    @classmethod
    def from_environment(cls):
        path = os.getenv('INCIDENT_SERVICES_FILE')
        return cls.from_file(path) if path else cls()

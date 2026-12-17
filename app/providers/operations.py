"""Operator changes never accept arbitrary URLs, credential names or repair commands."""
from dataclasses import replace
import json
import os
from pathlib import Path
import re

from incidents.support import IncidentError
from providers.registry import ServiceBinding, ServiceRegistry


def key(binding):
    return binding.tenant_id, binding.service, binding.environment


def bridge_routes(registry):
    path = os.getenv('OPSPILOT_ROUTES_FILE')
    if not path:
        return ()
    records = json.loads(Path(path).read_text(encoding='utf-8'))['routes']
    if not 1 <= len(records) <= 64:
        raise ValueError('invalid route count')
    seen, secrets, routes = set(), set(), []
    for row in records:
        scope = row['tenant_id'], row['service'], row['environment']
        binding = next((b for b in registry._bindings if key(b) == scope), None)
        prefix = row['prefix']
        previous = row.get('previous_versions', [])
        if (not isinstance(previous, list) or row['version'] in previous or
                not all(isinstance(v,str) and 1 <= len(v) <= 40 for v in previous)):
            raise ValueError('invalid previous_versions')
        if not binding or scope in seen or not re.fullmatch('[A-Z][A-Z0-9_]{0,39}_', prefix):
            raise ValueError('unknown or ambiguous bridge route')
        seen.add(scope)
        source = binding.observations.get('alerts', {})
        if (binding.version != row['version'] or source.get('owner') != row['owner']
                or source.get('source') != row['source'] or source.get('authorization_env') != prefix + 'ALERT_READ_TOKEN'
                or source.get('retry_env') not in (None, prefix + 'RETRY_TOKEN')):
            raise ValueError('bridge and registered alert source must agree')
        for suffix in ['BRIDGE_TOKEN', 'ALERT_READ_TOKEN'] + (['RETRY_TOKEN'] if source.get('retry_env') else []):
            token = os.getenv(prefix + suffix, '')
            if not 32 <= len(token) <= 512 or token in secrets or not token.isascii() or any(c.isspace() for c in token):
                raise ValueError('missing or duplicate route credential')
            secrets.add(token)
        routes.append((prefix + 'BRIDGE_TOKEN', row))
    return tuple(routes)


def edited_registry(base, rows):
    bindings = {key(b): b for b in base._bindings}
    disabled = set()
    for row in rows:
        scope = row['tenant_id'], row['service'], row['environment']
        b = bindings.get(scope)
        if not b:
            b = ServiceBinding(row['tenant_id'], (row['actor'],), row['service'], row['environment'], row['version'])
        elif not b.observations.get('alerts') and not b.repairs:
            b = replace(b, version=row['version'])
        bindings[scope] = b
        if not row['enabled']:
            disabled.add(scope)
    active = ServiceRegistry([b for k,b in bindings.items() if k not in disabled], base.provider_factory)
    return active, bindings, disabled


def latest(conn):
    return conn.execute('''SELECT DISTINCT ON (tenant_id,service,environment) *
        FROM service_edits ORDER BY tenant_id,service,environment,revision DESC''').fetchall()


def can_edit(binding, actor):
    owner = binding.observations.get('alerts', {}).get('owner', binding.users[0])
    return actor.role == 'operator' and actor.user_id == owner and actor.tenant_id == binding.tenant_id


def directory(service, actor):
    if actor.role != 'operator':
        raise IncidentError('OPERATOR_REQUIRED', 403)
    service.start()
    base = service.base_services
    rows = []
    if hasattr(service._store, 'pool'):
        with service._store.pool.connection() as conn:
            rows = latest(conn)
    _, bindings, disabled = edited_registry(base, rows)
    revisions = {(r['tenant_id'], r['service'], r['environment']): r['revision'] for r in rows}
    return [dict(service=b.service, environment=b.environment, version=b.version,
                 owner=b.observations.get('alerts', {}).get('owner', b.users[0]),
                 sources=[name for name in ('alerts','prometheus','loki','deployments','readiness') if b.observations.get(name)],
                 enabled=k not in disabled, revision=revisions.get(k, 0), editable=can_edit(b, actor),
                 version_locked=bool(b.observations.get('alerts') or b.repairs))
            for k,b in bindings.items() if actor.tenant_id == b.tenant_id and actor.user_id in b.users]


def edit(service, actor, payload):
    if actor.role != 'operator':
        raise IncidentError('OPERATOR_REQUIRED', 403)
    service.start()
    if not hasattr(service._store, 'pool'):
        raise IncidentError('POSTGRES_REQUIRED', 503)
    k = actor.tenant_id, payload.service, payload.environment
    with service._admission_lock:
        with service._store.pool.connection() as conn:
            conn.execute('SELECT pg_advisory_xact_lock(724196034)')
            rows = latest(conn)
            _, bindings, _ = edited_registry(service.base_services, rows)
            current = bindings.get(k)
            if current and not can_edit(current, actor):
                raise IncidentError('OWNER_REQUIRED', 403)
            if bool(current) != (payload.revision is not None):
                raise IncidentError('SERVICE_EXISTS_OR_CHANGED')
            if current and (current.repairs or current.observations.get('alerts')) and payload.version != current.version:
                raise IncidentError('CHANGE_VERSION_IN_ROUTING_CONFIG')
            revision = next((r['revision'] for r in rows if (r['tenant_id'],r['service'],r['environment']) == k), 0)
            if revision != (payload.revision or 0):
                raise IncidentError('REVISION_CONFLICT')
            conn.execute('''INSERT INTO service_edits(tenant_id,service,environment,revision,actor,version,enabled)
                VALUES(%s,%s,%s,%s,%s,%s,%s)''', (*k, revision+1, actor.user_id, payload.version, payload.enabled))
            updated, _, _ = edited_registry(service.base_services, latest(conn))
        service.services = updated
    return {'revision': revision + 1}

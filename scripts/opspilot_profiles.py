"""把每个服务的一份登记转换为 Go 与工作台共用的配置。令牌只传入进程环境。"""
import argparse
import json
import os
from pathlib import Path
import re
import secrets


WORKBENCH_KEYS = ('ALERT_READ_TOKEN', 'BRIDGE_TOKEN', 'DEPLOYMENT_READ_TOKEN', 'RETRY_TOKEN')
CONTROL_KEYS = (*WORKBENCH_KEYS, 'ALERT_TOKEN', 'DEPLOYMENT_TOKEN')
IDENTITY = ('tenant_id', 'service', 'environment', 'version')
ROUTE_KEYS = {*IDENTITY, 'source', 'owner', 'prefix', 'rules', 'jobs', 'previous_versions',
              'label_service', 'label_environment'}


def read_json(path):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError(f'{path.name} 存在重复字段')
        return obj
    return json.loads(path.read_text(encoding='utf-8-sig'), object_pairs_hook=unique)


def document(root, folder, name):
    path = root / folder / (name + '.json')
    if not path.resolve().is_relative_to(root.resolve()) or path.is_symlink():
        raise ValueError(f'{folder}/{name}.json 必须在本站点内')
    data = read_json(path)
    if not isinstance(data, dict):
        raise ValueError(f'{folder}/{name}.json 必须是 JSON 对象')
    return data


def check_routes(routes):
    if not isinstance(routes, list) or not 1 <= len(routes) <= 64:
        raise ValueError('每个站点需要 1 至 64 条路由')
    seen = set()
    for i, row in enumerate(routes, 1):
        if not isinstance(row, dict) or set(row) - ROUTE_KEYS:
            raise ValueError(f'路由 {i} 含未知字段')
        prefix = row.get('prefix')
        if (not isinstance(prefix, str) or not re.fullmatch('[A-Z][A-Z0-9_]{0,39}_', prefix)
                or prefix.startswith('OPSPILOT_')):
            raise ValueError(f'路由 {i} 的令牌前缀无效')
        for key in ('source', 'tenant_id', 'owner', 'service'):
            if not isinstance(row.get(key), str) or not re.fullmatch('[A-Za-z0-9_-]{1,80}', row[key]):
                raise ValueError(f'路由 {i} 的 {key} 无效')
        if row.get('environment') not in ('production', 'staging'):
            raise ValueError(f'路由 {i} 的 environment 无效')
        for key, limit in (('version', 40), ('label_service', 80), ('label_environment', 80)):
            value = row.get(key)
            if not isinstance(value, str) or not value.strip() or value.strip() != value or len(value) > limit or not value.isprintable():
                raise ValueError(f'路由 {i} 的 {key} 无效')
        rules = row.get('rules')
        if (not isinstance(rules, list) or not rules
                or not all(isinstance(r, str) and re.fullmatch('[A-Za-z0-9_-]{1,80}', r) for r in rules)
                or len(set(rules)) != len(rules)):
            raise ValueError(f'路由 {i} 需要非空、不重复的告警名称列表')
        jobs = row.get('jobs', [])
        if not isinstance(jobs, list) or not all(isinstance(j, str) and j and j == j.strip()
                and j.isprintable() and len(j) <= 80 and ',' not in j for j in jobs):
            raise ValueError(f'路由 {i} 的 jobs 无效')
        for key in (prefix, ('source', row['source'], row['service'], row['environment']),
                    ('tenant', row['tenant_id'], row['service'], row['environment'])):
            if key in seen:
                raise ValueError(f'路由 {i} 的前缀、来源范围或服务归属重复')
            seen.add(key)


def check_tokens(tokens, expected):
    if not isinstance(tokens, dict) or set(tokens) != set(expected):
        raise ValueError('路由令牌缺失或包含未授权的字段')
    seen = set()
    for value in tokens.values():
        if (not isinstance(value, str) or not 32 <= len(value) <= 512 or not value.isascii()
                or not value.isprintable() or ' ' in value or value in seen):
            raise ValueError('路由令牌无效或重复')
        seen.add(value)


def workbench_tokens(config):
    """旧站点使用带前缀的单个凭据文件，新增服务的凭据由 configure 单独读取。"""
    rows = read_json(config/'routes.json')['routes']
    check_routes(rows)
    tokens = read_json(config/'bridge.local.json')
    check_tokens(tokens, [row['prefix']+key for row in rows for key in WORKBENCH_KEYS])
    return tokens


def registration(entry, control, prom):
    if set(entry) - {'route', 'users', 'dependencies', 'observations'} or not isinstance(entry.get('route'), dict):
        raise ValueError('服务文件需要 route，仅可附加 users、dependencies 和 observations')
    route = entry['route']
    route.setdefault('label_service', route.get('service'))
    route.setdefault('label_environment', route.get('environment'))
    check_routes([route])
    obs = entry.get('observations', {})
    if not isinstance(obs, dict) or {'alerts', 'deployments'} & obs.keys():
        raise ValueError('告警与发布记录地址由站点统一指定')
    prefix = route['prefix']
    obs['alerts'] = dict(url=control, source=route['source'], owner=route['owner'],
                         authorization_env=prefix+'ALERT_READ_TOKEN', retry_env=prefix+'RETRY_TOKEN')
    obs['deployments'] = dict(url=control, authorization_env=prefix+'DEPLOYMENT_READ_TOKEN')
    if prom:
        obs.setdefault('prometheus', dict(url=prom))
    binding = {k: route[k] for k in IDENTITY}
    binding.update(users=entry.get('users', [route['owner']]), observations=obs,
                   dependencies=entry.get('dependencies', []))
    return route, binding


def write_json(path, data):
    # 输出稳定字节，便于比对工作台和云端使用的路由。拒绝覆盖已有文件。
    with path.open('xb') as out:
        out.write((json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2)+'\n').encode())


def load_site(root, mode, address, prom_port=None):
    root = Path(root).resolve()
    settings = read_json(root/'platform.json')
    if (not isinstance(settings, dict) or settings.get('mode') != mode
            or mode not in ('standalone', 'workbench')
            or set(settings) - {'mode', 'services', 'include_existing', 'event_mode', 'automation', 'prometheus'}):
        raise ValueError('platform.json 站点模式不符或字段无效')
    names = settings.get('services')
    if (not isinstance(names, list) or not 1 <= len(names) <= 64
            or not all(isinstance(n, str) and re.fullmatch('[a-z][a-z0-9_-]{0,63}', n) for n in names)
            or len(set(names)) != len(names)):
        raise ValueError('services 需要唯一的小写服务文件名，不带扩展名')
    if (any(type(settings.get(key, False)) is not bool for key in ('include_existing', 'automation'))
            or settings.get('event_mode', 'off') not in ('off', 'active')):
        raise ValueError('站点开关无效')
    if mode == 'workbench' and ('prometheus' in settings or settings.get('automation')
                                or settings.get('event_mode', 'off') != 'off'):
        raise ValueError('独立工作台只允许既定隧道，禁止自动诊断，事件聚合由云端管理')
    if 'prometheus' in settings and (not isinstance(settings['prometheus'], str) or not settings['prometheus']):
        raise ValueError('prometheus 应为站点的指标查询地址')
    if not settings.get('include_existing') and ((root/'routes.json').exists() or (root/'services.json').exists()):
        raise ValueError('已有站点请启用 include_existing，防止原有服务被覆盖')
    routes, services = [], []
    if settings.get('include_existing'):
        routes = read_json(root/'routes.json')['routes']
        services = read_json(root/'services.json')['services']
        check_routes(routes)
    prom = f'http://127.0.0.1:{prom_port}' if mode == 'workbench' else settings.get('prometheus')
    for name in names:
        entry = document(root, 'services', name)
        if mode == 'workbench' and (not isinstance(entry.get('observations'), dict)
                                    or set(entry['observations']) != {'metrics'}
                                    or not entry['observations']['metrics']):
            raise ValueError('独立工作台仅允许通过既定隧道查询登记的 metrics')
        route, service = registration(entry, 'http://'+address, prom)
        routes.append(route)
        services.append(service)
    check_routes(routes)
    return settings, routes, services


def configure(root, target, env, mode, address, prom_port=None):
    """按启动模式分配凭据。返回的路径仅在本次监督进程的生命周期内有效。"""
    root = root.resolve()
    settings, routes, services = load_site(root, mode, address, prom_port)
    keys = WORKBENCH_KEYS if mode == 'workbench' else CONTROL_KEYS
    names = settings['services']
    base = routes[:-len(names)]
    tokens = {r['prefix']+k: env.get(r['prefix']+k) for r in base for k in keys}
    for name, route in zip(names, routes[len(base):], strict=True):
        material = document(root, 'secrets', name)
        check_tokens(material, keys)
        tokens.update({route['prefix']+key: value for key, value in material.items()})
    check_tokens(tokens, [r['prefix']+k for r in routes for k in keys])
    if mode == 'workbench' and any(env.get(r['prefix']+k) for r in routes
                                   for k in ('ALERT_TOKEN', 'DEPLOYMENT_TOKEN')):
        raise ValueError('独立工作台不能持有告警或发布写入令牌')
    if env.get('OPSPILOT_TOKYO_SSH_CONFIG'):
        # 兼容已部署的单路由同步器。只向它交付原站点的登记和写入凭据。
        if len(base) != 1 or (base[0]['service'], base[0]['environment'], base[0]['label_environment']) != (
                'sopilot-tokyo', 'production', 'tokyo'):
            raise ValueError('东京同步必须保留原有的单条东京路由')
        write_json(target/'relay-route.json', {'routes': base})
        env['OPSPILOT_TOKYO_ROUTES_FILE'] = str(target/'relay-route.json')
    write_json(target/'routes.json', {'routes': routes})
    write_json(target/'services.json', {'services': services})
    env.update(tokens, OPSPILOT_CONTROL_ADDR=address, OPSPILOT_ROUTES_FILE=str(target/'routes.json'),
               INCIDENT_SERVICES_FILE=str(target/'services.json'))
    if mode == 'standalone':
        env['OPSPILOT_EVENT_MODE'] = settings.get('event_mode', 'off')
        env['OPSPILOT_EVENT_RULES_FILE'] = str(root/'policies/events.json') if env['OPSPILOT_EVENT_MODE']=='active' else ''
        env['OPSPILOT_AUTOMATION_FILE'] = str(root/'policies/automation.json') if settings.get('automation') else ''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('profile', type=Path)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--export-routes', type=Path, help='只导出路由，供云端 Go 使用')
    action.add_argument('--init-secrets', action='store_true', help='仅为单机站点生成缺少的凭据文件')
    args = parser.parse_args()
    root = args.profile.resolve()
    mode = read_json(root/'platform.json')['mode']
    settings, routes, _ = load_site(root, mode, '127.0.0.1:18092', 19094)
    if args.export_routes:
        write_json(args.export_routes, {'routes': routes})
        print(f'已导出 {len(routes)} 条路由，请在两端分别执行配置检查。')
        return
    if mode != 'standalone':
        parser.error('独立工作台使用云端分发的四类令牌，不能自行生成')
    folder = root/'secrets'
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.resolve().parent != root or folder.is_symlink():
        parser.error('凭据目录必须位于本站点内')
    count = 0
    for name in settings['services']:
        path = folder/(name+'.json')
        if not path.exists():
            with open(path, 'x', encoding='ascii',
                      opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
                json.dump({k: secrets.token_hex(32) for k in CONTROL_KEYS}, stream, indent=2)
            count += 1
    print(f'新增 {count} 份凭据，已存在的文件保持原样。')


if __name__ == '__main__':
    main()

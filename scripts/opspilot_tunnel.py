"""独立工作台仅从显式配置建立三条 SSH 转发。"""
import ipaddress
import os
import shutil

CONTROL = '10.253.113.2:8091'
PROM = '10.253.113.3:9090'


def command(home, web, control, prom, env=os.environ):
    host = str(ipaddress.IPv4Address(env['OPSPILOT_SSH_HOST']))
    port = int(env.get('OPSPILOT_SSH_PORT', '22'))
    gateway = str(ipaddress.IPv4Address(env.get('OPSPILOT_GATEWAY', '10.253.113.1')))
    if gateway != '10.253.113.1' and not (
            gateway == '10.253.113.5' and host == '127.0.0.1' and env.get('OPSPILOT_DRILL') == 'offline'):
        raise ValueError('反向转发必须绑定指定专网网关')
    ports = {web, int(control.split(':')[-1]), prom}
    if (control != f'127.0.0.1:{int(control.split(":")[-1])}' or len(ports) != 3
            or ports & {5174, 8091, 16379} or not all(1024 <= p <= 65535 for p in ports)
            or not 1 <= port <= 65535):
        raise ValueError('工作台和正向转发须分别使用独立回环端口')
    ssh = shutil.which('ssh')
    key, hosts = home/'tunnel_key', home/'known_hosts'
    if not ssh or not all(p.is_file() and p.stat().st_size for p in (key, hosts)):
        raise ValueError('请安装 OpenSSH 并配置专用密钥和已核验的主机指纹')
    return [ssh, '-F', 'none', '-NT', '-p', str(port), '-i', str(key),
            '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-o', 'IdentityAgent=none',
            '-o', 'StrictHostKeyChecking=yes', '-o', 'GlobalKnownHostsFile=none',
            '-o', f'UserKnownHostsFile="{hosts.as_posix()}"',
            '-o', 'ExitOnForwardFailure=yes', '-o', 'ConnectTimeout=8',
            '-o', 'ServerAliveInterval=10', '-o', 'ServerAliveCountMax=3',
            '-L', f'{control}:{CONTROL}', '-L', f'127.0.0.1:{prom}:{PROM}',
            '-R', f'{gateway}:25175:127.0.0.1:{web}', 'tunnel@'+host]


def validate(registry, routes, control, prom):
    if not routes or len(routes) != len(registry._bindings) or not os.getenv('POSTGRES_DSN'):
        raise ValueError('缺少独立工单库或服务路由')
    if any(os.getenv(k) for k in ('OPSPILOT_AUTOMATION_FILE', 'OPSPILOT_TOKYO_SSH_CONFIG',
                                  'OPSPILOT_CONTROL_DSN', 'OPSPILOT_DB_CONTAINER', 'OPSPILOT_REDIS_URL')):
        raise ValueError('独立工作台禁止自动策略、东京同步及控制库或容器配置')
    if os.getenv('OPSPILOT_REPAIRS_ENABLED') == '1' or os.getenv('OPSPILOT_DRILL') not in (None, 'offline'):
        raise ValueError('独立工作台仅支持只读诊断')
    tokens = set()
    for _, row in routes:
        prefix = row['prefix']
        binding = next(b for b in registry._bindings if (b.tenant_id, b.service, b.environment) ==
                       (row['tenant_id'], row['service'], row['environment']))
        obs = binding.observations
        if (binding.repairs or set(obs) - {'alerts', 'prometheus', 'metrics', 'deployments'}
                or obs['alerts'].get('retry_env') != prefix+'RETRY_TOKEN'
                or obs['alerts']['url'] != 'http://'+control
                or obs.get('deployments') != dict(url='http://'+control, authorization_env=prefix+'DEPLOYMENT_READ_TOKEN')
                or obs.get('prometheus') != dict(url=f'http://127.0.0.1:{prom}') or not obs.get('metrics')):
            raise ValueError('核对告警操作凭据、指标白名单与两条正向转发地址')
        for kind in ('BRIDGE', 'ALERT_READ', 'RETRY', 'DEPLOYMENT_READ'):
            value = os.getenv(prefix+kind+'_TOKEN', '')
            if not 32 <= len(value) <= 512 or not value.isascii() or not value.isprintable() or ' ' in value or value in tokens:
                raise ValueError('缺少或复用工作台凭据')
            tokens.add(value)

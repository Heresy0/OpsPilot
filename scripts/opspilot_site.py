"""Start a provisioned, loopback-only Windows installation without secrets on command lines."""
import hashlib
import os
from pathlib import Path
import re
import runpy
import secrets
import sys
import time

if __package__:
    from .opspilot_state import read_state
else:
    from opspilot_state import read_state

ROOT = Path(__file__).resolve().parents[1]
HOME = ROOT / 'tmp' / 'opspilot-v1'


def init_observer(home):
    # 目录已存在时让 mkdir 报错，避免重复初始化覆盖正在使用的 Redis 凭据。
    directory = home / 'redis'
    directory.mkdir(mode=0o700)
    password = secrets.token_hex(32)
    verifier = hashlib.sha256(password.encode('ascii')).hexdigest()
    (directory / 'observer.password').write_text(password, encoding='ascii')
    # 观察模式只允许写统计键和 :observe 配额桶，避免误扣实际派发配额。
    (directory / 'redis.acl').write_text(
        'user default off\n'
        f'user opspilot on #{verifier} ~ops:v11:stats:* ~ops:v11:dispatch:sopilot-local:*:observe '
        '-@all +ping +hello +eval +get +set +mget +hmget +hset +hincrby +expire +time\n',
        encoding='ascii', newline='\n')


def receiver_settings(home, active, config=None):
    # 只有当前制品与配置中的 release 一致时才启用批写、共享派发池和 Redis 观察。
    # 回退到旧制品时先用保守默认值，避免沿用新版本的开关。
    env = dict(OPSPILOT_HOTSPOT_MODE='off', OPSPILOT_REDIS_URL='', OPSPILOT_REDIS_NAMESPACE='',
               OPSPILOT_ALERT_BATCH_WRITE='false', OPSPILOT_DISPATCH_WORKERS='',
               OPSPILOT_DISPATCH_PER_ROUTE='', OPSPILOT_SERVICE_MAX_AUTO_PENDING='0')
    path = (config or home) / 'v11.local.json'
    if not path.exists():
        return env
    options = read_state(path)
    if not active or options['release'] != active:
        return env
    batch, workers = options['batch_write'], options['workers']
    if type(batch) is not bool or (workers is not None and (type(workers) is not int or not 1 <= workers <= 64)):
        raise ValueError('invalid site dispatch settings')
    env.update(OPSPILOT_ALERT_BATCH_WRITE=str(batch).lower(), OPSPILOT_DISPATCH_WORKERS=str(workers or ''))
    if options['mode'] == 'off':
        return env
    if options['mode'] != 'observe':
        raise ValueError('local observer supports off or observe')
    password = (home / 'redis' / 'observer.password').read_text(encoding='ascii').strip()
    if not re.fullmatch('[0-9a-f]{64}', password):
        raise ValueError('invalid observer credential')
    env.update(OPSPILOT_HOTSPOT_MODE='observe', OPSPILOT_REDIS_NAMESPACE='sopilot-local',
               OPSPILOT_REDIS_URL=f'redis://opspilot:{password}@127.0.0.1:16379/0')
    return env


def environment():
    config = ROOT / 'config' / 'sopilot'
    # 仅在整个站点目录不存在时兼容旧布局，避免把新路由与旧凭据拼在一起。
    try:
        config.stat()
    except FileNotFoundError:
        config = HOME
        auth = ROOT / '.auth.local.json'
    else:
        auth = config / 'auth.json'
        read_state(config / 'config.json')
        os.environ['CONFIG_PATH'] = str(config / 'config.json')
    site = read_state(config / 'site.json')
    if not all(isinstance(site[k], str) and site[k] for k in ('workbench_dsn', 'control_dsn', 'ssh_config')):
        raise ValueError('incomplete local deployment')
    keys = {'ALERT_TOKEN', 'BRIDGE_TOKEN', 'ALERT_READ_TOKEN', 'DEPLOYMENT_READ_TOKEN',
            'DEPLOYMENT_TOKEN', 'RETRY_TOKEN'}
    if set(site['tokens']) != keys:
        raise ValueError('missing route credentials')
    # 清掉终端可能遗留的其他站点设置，再为本站点的子进程准备环境变量。
    for key in list(os.environ):
        if key.startswith(('OPSPILOT_', 'PGSERVICE', 'PGHOST', 'PGPORT', 'PGUSER')):
            os.environ.pop(key)
    # Go 的 routing.Load 通过 OPSPILOT_ROUTES_FILE 找到路由，再按路由的 prefix 读取令牌。
    os.environ.update({'SOPILOT_'+k: v for k,v in site['tokens'].items()})
    os.environ.update(
        POSTGRES_DSN=site['workbench_dsn'], OPSPILOT_CONTROL_DSN=site['control_dsn'],
        INCIDENT_SERVICES_FILE=str(config / 'services.json'), INCIDENT_AUTH_FILE=str(auth),
        OPSPILOT_ROUTES_FILE=str(config / 'routes.json'), OPSPILOT_AUTOMATION_FILE='', OPSPILOT_DRILL='',
        OPSPILOT_HOME=str(HOME), OPSPILOT_PORT='5174', OPSPILOT_CONTROL_ADDR='127.0.0.1:8091',
        OPSPILOT_BRIDGE_URL='http://127.0.0.1:5174', OPSPILOT_DB_CONTAINER='it-incident-local-postgres-1',
        OPSPILOT_TOKYO_SSH_CONFIG=site['ssh_config'], INCIDENT_WORKER_RULE='',
        INCIDENT_CHECKPOINT_MODE='postgres_v1', INCIDENT_MAX_CONCURRENCY='2',
        OPSPILOT_SERVICE_CONCURRENCY='1', OPSPILOT_MAX_PENDING='100', PYTHONUTF8='1')
    return config


if __name__ == '__main__':
    if sys.argv[1:] == ['init-observer']:
        init_observer(HOME)
    elif sys.argv[1:] == ['status']:
        for file in ('status.json', 'relay.json'):
            path = HOME / file
            try:
                state = read_state(path)
            except FileNotFoundError:
                print(file, 'not started')
            else:
                age = time.time() - state.get('timestamp', state.get('heartbeat', 0))
                print(file, 'stale' if age > (55 if file == 'relay.json' else 20) else 'current', state)
    else:
        config = environment()
        if sys.argv[1:] in (['up'], ['check']):
            manifest = HOME / 'release.json'
            active = read_state(manifest)['active'] if manifest.exists() else None
            os.environ.update(receiver_settings(HOME, active, config))
        # 通用启动器在加载模块时就会读取运行目录和端口，所以必须先准备好环境变量。
        runpy.run_path(str(ROOT/'scripts'/'opspilot.py'), run_name='__main__')

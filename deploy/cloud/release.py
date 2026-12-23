"""Linux 强制命令。只替换同一配置、同一数据库版本的 Go 镜像。"""
from datetime import datetime, timezone
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import subprocess
import sys

BASE = Path('/opt/opspilot')
PRIVATE = Path('/etc/opspilot')
DOC = Path('/var/lib/docpilot')
REPO = 'ghcr.io/heresy0/opspilot-control@'
COMPOSE = BASE/'compose.yaml'
FILES = ('compose.yaml', 'routes.json', 'events.json', 'cloud.env', 'redis.acl')
MOUNTS = {'routes.json': '/etc/routes.json', 'events.json': '/etc/events.json'}
TOKEN_KEYS = ('ALERT_TOKEN', 'ALERT_READ_TOKEN', 'BRIDGE_TOKEN', 'RETRY_TOKEN',
              'DEPLOYMENT_TOKEN', 'DEPLOYMENT_READ_TOKEN')


def token_names(routes):
    require(isinstance(routes, list) and 1 <= len(routes) <= 64, '路由数量无效')
    prefixes = [row['prefix'] for row in routes]
    require(all(isinstance(p, str) and re.fullmatch('[A-Z][A-Z0-9_]{0,39}_', p)
                and not p.startswith('OPSPILOT_') for p in prefixes)
            and len(set(prefixes)) == len(prefixes), '路由前缀无效或重复')
    return [p+k for p in prefixes for k in TOKEN_KEYS]


def materials(compose):
    # 老快照的令牌在 cloud.env 中。只根据被审批的 Compose 决定材料清单。
    return FILES + (('routes.env',) if 'routes.env' in compose.read_text(encoding='utf-8') else ())


def route_tokens(root, compose):
    expected = token_names(json.loads((root/'routes.json').read_bytes())['routes'])
    separate = 'routes.env' in materials(compose)
    lines = (root/('routes.env' if separate else 'cloud.env')).read_text(encoding='utf-8').splitlines()
    pairs = [line.partition('=') for line in lines if line and (separate or line.partition('=')[0] in expected)]
    values = {k: v for k, _, v in pairs}
    # env_file 不允许注入其他环境变量，也不接受会触发 Compose 插值的字符。
    require(set(values) == set(expected) and len(pairs) == len(expected) == len(set(values.values()))
            and all(re.fullmatch('[A-Za-z0-9._~+/=-]{32,512}', v) for v in values.values()),
            '云端路由凭据缺失、复用或含非法字段')
    return values


def frozen():
    return PRIVATE/'frozen'


def manifest():
    # 只发布配置内容摘要与预期只读挂载。密钥材料仅在主机内逐字节核对。
    root = frozen()
    return dict(compose=hashlib.sha256((root/'compose.yaml').read_bytes()).hexdigest(),
                mounts=[dict(type=kind, source=source, target=target, read_only=ro,
                             sha256=hashlib.sha256(Path(source).read_bytes()).hexdigest())
                        for kind, source, target, ro in expected_mounts()])


def freeze():
    # 仅首次安装或独立维护时由主机管理员执行，绝不在镜像更新时生成或覆盖。
    route_tokens(PRIVATE, COMPOSE)
    root = frozen()
    root.mkdir(mode=0o700)
    for name in materials(COMPOSE):
        src = COMPOSE if name == 'compose.yaml' else PRIVATE/name
        path = root/name
        path.write_bytes(src.read_bytes())
        if os.name == 'posix':
            path.chmod(0o444 if name in MOUNTS or name == 'redis.acl' else 0o400)
    path = root/'manifest.json'
    path.write_text(json.dumps(manifest(), sort_keys=True), encoding='ascii')
    if os.name == 'posix':
        path.chmod(0o400)
        root.chmod(0o500)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_files(request, *, sources=True):
    root = frozen()
    path = root/'manifest.json'
    files = materials(root/'compose.yaml')
    for item in [root, path, *(root/name for name in files)]:
        info = item.lstat()
        require(not item.is_symlink() and (item == root or item.is_file() and info.st_nlink == 1)
                and (os.name != 'posix' or (info.st_uid == os.geteuid() and not info.st_mode & 0o222)),
                '配置快照权限异常')
    data = path.read_bytes()
    actual = manifest()
    require(hashlib.sha256(data).hexdigest() == request['config'] and json.loads(data) == actual
            and request['compose'] == actual['compose'], '配置快照与审批不符')
    if sources:
        for name in files:
            src = COMPOSE if name == 'compose.yaml' else PRIVATE/name
            require(not src.is_symlink() and src.read_bytes() == (root/name).read_bytes(),
                    '主机配置已变化，需单独评审')


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def validate(request, approval):
    require(isinstance(request, dict) and set(request) == {'revision', 'config', 'compose', 'digest', 'current'}
            and all(isinstance(x, str) for x in request.values())
            and re.fullmatch('[a-f0-9]{40}', request['revision'])
            and all(re.fullmatch('sha256:[a-f0-9]{64}', request[k]) for k in ('digest', 'current'))
            and request['current'] != request['digest'], '无效发布请求')
    require(approval == request, '缺少对应审批')
    verify_files(request)


def run(*args, image=None):
    env = dict(PATH='/usr/bin:/bin', HOME='/root')
    if image:
        env.update(CONTROL_IMAGE=REPO+image, PRIVATE_DIR=str(frozen()))
        args = ('compose', '-p', 'opspilot-cloud', '--env-file', str(frozen()/'cloud.env'),
                '-f', str(frozen()/'compose.yaml'), *args)
    result = subprocess.run(['docker', *args], env=env, capture_output=True, timeout=240)
    require(result.returncode == 0, 'Docker 操作失败')
    return result.stdout.decode().strip()


def schema(image):
    installed = run('exec', '-T', 'postgres', 'psql', '-XAt', '-U', 'opspilot', '-d', 'opspilot_control',
                    '-c', 'select array_agg(version order by version) from opspilot_control.schema_versions',
                    image=image)
    require(installed == '{1,2,3}', '控制库不兼容，停止切换')


def probe(image):
    cid = run('ps', '-q', 'control', image=image)
    require(cid and run('inspect', '-f', '{{.Image}}', cid) ==
            run('image', 'inspect', '-f', '{{.Id}}', REPO+image), '运行镜像不匹配')
    conn = HTTPConnection('10.253.113.2', 8091, timeout=5)
    root = frozen()
    config = route_tokens(root, root/'compose.yaml')
    prefix = json.loads((root/'routes.json').read_bytes())['routes'][0]['prefix']
    try:
        for path in ('/healthz', '/readyz', '/metrics'):
            headers = {'Authorization': 'Bearer '+config[prefix+'ALERT_READ_TOKEN']} if path == '/metrics' else {}
            conn.request('GET', path, headers=headers)
            response = conn.getresponse()
            require(response.status == 200, '控制服务探测失败')
            raw = response.read()
            if path == '/metrics':
                require(b'opspilot_dispatch_depth ' in raw, '缺少派发指标')
                for line in raw.decode().splitlines():
                    if line.startswith(('opspilot_dispatch_depth ', 'opspilot_dispatch_inflight ',
                                        'opspilot_oldest_dispatch_seconds ', 'opspilot_dispatch_failed ')):
                        print(line)
            else:
                require(json.loads(raw)['hotspots'] in ('warming', 'ready'), '热点观察异常')
    finally:
        conn.close()


def control_config(image):
    model = json.loads(run('config', '--format', 'json', image=image))
    control = model['services']['control']
    env = control['environment']
    require(model['name'] == 'opspilot-cloud' and control['image'] == REPO+image
            and env['OPSPILOT_HOTSPOT_MODE'] == 'observe'
            and env['OPSPILOT_BRIDGE_URL'] == 'http://10.253.113.1:25175'
            and env['OPSPILOT_ROUTES_FILE'] == MOUNTS['routes.json']
            and env['OPSPILOT_EVENT_RULES_FILE'] == MOUNTS['events.json']
            and model['networks']['monitor']['name'] == 'opspilot-monitor', '目标项目配置不符')
    mounts = sorted((m['type'], m['source'], m['target'], m.get('read_only')) for m in control['volumes'])
    require(mounts == expected_mounts(), 'Compose 挂载与审批不符')
    require({k: v for k, v in env.items() if k.endswith('_TOKEN')} ==
            route_tokens(frozen(), frozen()/'compose.yaml'), 'Compose 路由令牌与冻结配置不符')
    return env


def expected_mounts():
    return sorted(('bind', str(frozen()/name), target, True) for name, target in MOUNTS.items())


def check_live(image, env):
    live = json.loads(run('inspect', run('ps', '-q', 'control', image=image)))[0]
    mounts = sorted((m['Type'], m['Source'], m['Destination'], m['RW'] is False) for m in live['Mounts'])
    actual = {k: v for k, v in (s.split('=', 1) for s in live['Config']['Env'])
              if k.startswith('OPSPILOT_') or k.endswith('_TOKEN')}
    require(mounts == expected_mounts() and actual == env, '当前挂载或环境已变化，需单独评审')


def switch(image, env):
    run('up', '-d', '--no-deps', '--pull', 'never', '--wait', '--wait-timeout', '60', 'control', image=image)
    probe(image)
    check_live(image, env)


def deploy(request):
    old, new = request['current'], request['digest']
    schema(old)
    probe(old)
    verify_files(request)
    env = control_config(old)
    check_live(old, env)
    run('pull', REPO+new)
    revision = run('image', 'inspect', '-f', '{{.Os}}/{{.Architecture}} {{index .Config.Labels "org.opencontainers.image.revision"}}', REPO+new)
    require(revision == 'linux/amd64 '+request['revision'], '候选平台或提交不符')
    require(control_config(new) == env, '候选与回退配置不一致')
    for digest in (old, new):
        require(run('run', '--rm', '--network', 'none', REPO+digest, '--schema-version') == '3',
                '候选或回退镜像的迁移未评审')
    # 不让预检容器与在运行的实例争用专网静态地址。
    args = ['docker', 'run', '--rm', '--network', 'none']
    for name in env:
        args.extend(['--env', name])
    for _, source, target, _ in expected_mounts():
        args.extend(['-v', f'{source}:{target}:ro'])
    for image in (old, new):
        result = subprocess.run([*args, REPO+image, '--check-config'],
                                env=dict(env, PATH='/usr/bin:/bin', HOME='/root'), capture_output=True, timeout=30)
        require(result.returncode == 0, '镜像预检失败')
    schema(old)
    check_live(old, env)
    require(control_config(new) == env, '切换配置不匹配')
    verify_files(request)
    try:
        switch(new, env)
    except Exception:
        schema(old)
        verify_files(request, sources=False)
        require(control_config(old) == env, '回退配置不匹配')
        switch(old, env)
        raise
    print('云端探测通过，仍需核对工作台回执和完整热点窗口')


def main():
    import fcntl
    require(os.geteuid() == 0 and Path(__file__).resolve() == BASE/'release.py', '仅允许固定部署入口')
    installing = sys.argv[1:] == ['--freeze']
    require(installing or len(sys.argv) == 1, '无效参数')
    paths = [BASE, PRIVATE, COMPOSE, *(PRIVATE/name for name in materials(COMPOSE)[1:])]
    if not installing:
        paths.extend([DOC, PRIVATE/'approved.json'])
    for path in paths:
        info = path.lstat()
        require(not path.is_symlink() and info.st_uid == 0 and not info.st_mode & 0o022, '部署材料权限异常')
    require(not PRIVATE.stat().st_mode & 0o077, '私有目录权限必须为 0700')
    os.umask(0o077)
    if installing:
        print(freeze())
        return
    with (DOC/'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require((DOC/'active.json').is_file() and not (DOC/'gate/maintenance').exists()
                and not (DOC/'transaction.json').exists(), 'DocPilot 正在维护或未就绪')
        request = json.loads(sys.stdin.buffer.read(1025))
        approval = PRIVATE/'approved.json'
        validate(request, json.loads(approval.read_bytes()))
        record = PRIVATE/(datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+request['revision']+'.json')
        approval.rename(record)
        with (PRIVATE/'release.jsonl').open('a', encoding='utf-8') as log:
            def audit(status):
                log.write(json.dumps(dict(request, time=datetime.now(timezone.utc).isoformat(), status=status))+'\n')
                log.flush()
            audit('started')
            try:
                deploy(request)
            except Exception:
                audit('failed')
                raise
            audit('cloud_ready')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        sys.exit(str(exc) if type(exc) is RuntimeError else '未完成发布，请核查主机记录')

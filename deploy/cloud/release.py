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


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def validate(request, approval):
    require(isinstance(request, dict) and set(request) == {'revision', 'config', 'digest', 'current'}
            and all(isinstance(x, str) for x in request.values())
            and re.fullmatch('[a-f0-9]{40}', request['revision'])
            and all(re.fullmatch('sha256:[a-f0-9]{64}', request[k]) for k in ('digest', 'current'))
            and request['current'] != request['digest'], '无效发布请求')
    require(approval == request and request['config'] == hashlib.sha256(COMPOSE.read_bytes()).hexdigest(),
            '缺少对应审批或配置已变更')


def run(*args, image=None):
    env = dict(PATH='/usr/bin:/bin', HOME='/root')
    if image:
        env['CONTROL_IMAGE'] = REPO+image
        args = ('compose', '-p', 'opspilot-cloud', '--env-file', str(PRIVATE/'cloud.env'),
                '-f', str(COMPOSE), *args)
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
    config = dict(line.split('=', 1) for line in (PRIVATE/'cloud.env').read_text().splitlines() if '=' in line)
    try:
        for path in ('/healthz', '/readyz', '/metrics'):
            headers = {'Authorization': 'Bearer '+config['DP_ALERT_READ_TOKEN']} if path == '/metrics' else {}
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


def switch(image):
    schema(image)
    run('up', '-d', '--no-deps', '--pull', 'never', '--wait', '--wait-timeout', '60', 'control', image=image)
    probe(image)


def deploy(request):
    old, new = request['current'], request['digest']
    schema(old)
    probe(old)
    live = json.loads(run('inspect', run('ps', '-q', 'control', image=old)))[0]
    expected = json.loads(run('config', '--format', 'json', image=old))['services']['control']
    require(set(f'{k}={v}' for k, v in expected['environment'].items()) <= set(live['Config']['Env']),
            '当前配置已变化，需单独评审')
    run('pull', REPO+new)
    revision = run('image', 'inspect', '-f', '{{.Os}}/{{.Architecture}} {{index .Config.Labels "org.opencontainers.image.revision"}}', REPO+new)
    require(revision == 'linux/amd64 '+request['revision'], '候选平台或提交不符')
    model = json.loads(run('config', '--format', 'json', image=new))
    control = model['services']['control']
    require(model['name'] == 'opspilot-cloud' and control['image'] == REPO+new
            and control['environment']['OPSPILOT_HOTSPOT_MODE'] == 'observe'
            and control['environment']['OPSPILOT_BRIDGE_URL'] == 'http://10.253.113.1:25175'
            and model['networks']['monitor']['name'] == 'opspilot-monitor', '目标项目配置不符')
    for digest in (old, new):
        require(run('run', '--rm', '--network', 'none', REPO+digest, '--schema-version') == '3',
                '候选或回退镜像的迁移未评审')
    # 不让预检容器与在运行的实例争用专网静态地址。
    args = ['docker', 'run', '--rm', '--network', 'none']
    for name in control['environment']:
        args.extend(['--env', name])
    args.extend(['-v', f'{PRIVATE}/routes.json:/etc/routes.json:ro',
                 '-v', f'{PRIVATE}/events.json:/etc/events.json:ro', REPO+new, '--check-config'])
    result = subprocess.run(args, env=dict(control['environment'], PATH='/usr/bin:/bin', HOME='/root'),
                            capture_output=True, timeout=30)
    require(result.returncode == 0, '候选预检失败')
    try:
        switch(new)
    except Exception:
        switch(old)
        raise
    print('云端探测通过，仍需核对工作台回执和完整热点窗口')


def main():
    import fcntl
    require(os.geteuid() == 0 and Path(__file__).resolve() == BASE/'release.py', '仅允许固定部署入口')
    for path in (BASE, PRIVATE, DOC, COMPOSE, PRIVATE/'approved.json', PRIVATE/'cloud.env',
                 PRIVATE/'routes.json', PRIVATE/'events.json'):
        info = path.lstat()
        require(not path.is_symlink() and info.st_uid == 0 and not info.st_mode & 0o022, '部署材料权限异常')
    require(not PRIVATE.stat().st_mode & 0o077, '私有目录权限必须为 0700')
    os.umask(0o077)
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

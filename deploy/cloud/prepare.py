"""在新目录生成云端材料。增接服务时保留原站点凭据，不修改原快照。"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import secrets
import shutil
import sys

if __package__:
    from .release import route_tokens, token_names
else:
    from release import route_tokens, token_names


def write_env(path, values):
    with path.open('x', encoding='utf-8', newline='\n') as stream:
        path.chmod(0o600)
        for k, v in values.items():
            stream.write(f'{k}={v}\n')


def prepare(directory, namespace='docpilot-lab', *, routes=None, extend_from=None):
    source = routes or Path(__file__).with_name('routes.json')
    raw = source.read_bytes()
    rows = json.loads(raw)['routes']
    names = token_names(rows)
    tokens = {}
    if extend_from:
        old = json.loads((extend_from/'routes.json').read_bytes())['routes']
        if len(rows) <= len(old) or rows[:len(old)] != old:
            raise ValueError('扩容只允许在已有路由末尾追加服务')
        tokens = route_tokens(extend_from, extend_from/'compose.yaml')
        values = dict(line.split('=', 1) for line in (extend_from/'cloud.env').read_text(
            encoding='utf-8').splitlines() if '=' in line and not line.startswith('#'))
        for key in tokens:
            values.pop(key, None)
        namespace = values['REDIS_NAMESPACE']
    else:
        values = dict(PG_PASSWORD=secrets.token_hex(32), REDIS_PASSWORD=secrets.token_hex(32))
    if not re.fullmatch('[A-Za-z0-9_-]{1,64}', namespace):
        raise ValueError('无效 Redis 命名空间')
    tokens.update({name: secrets.token_hex(32) for name in names if name not in tokens})
    values.update(PRIVATE_DIR=directory.resolve().as_posix(), REDIS_NAMESPACE=namespace)
    directory.mkdir(mode=0o700)
    (directory/'routes.json').write_bytes(raw)
    if extend_from:
        shutil.copyfile(extend_from/'events.json', directory/'events.json')
        shutil.copyfile(extend_from/'redis.acl', directory/'redis.acl')
    else:
        verifier = hashlib.sha256(values['REDIS_PASSWORD'].encode()).hexdigest()
        (directory/'redis.acl').write_text(
            'user default off\n'
            f'user opspilot on #{verifier} ~ops:v11:stats:* ~ops:v11:dispatch:{namespace}:*:observe '
            '-@all +ping +hello +eval +get +set +mget +hmget +hset +hincrby +expire +time\n',
            encoding='ascii', newline='\n')
        if routes:
            (directory/'events.json').write_text('{"routes":[]}\n', encoding='ascii')
        else:
            shutil.copyfile(Path(__file__).with_name('events.json'), directory/'events.json')
    # 父目录仅宿主机管理账号可进入。容器只挂载所需单个文件。
    if sys.platform != 'win32':
        for name in ('routes.json', 'events.json', 'redis.acl'):
            (directory/name).chmod(0o444)
    write_env(directory/'cloud.env', values)
    write_env(directory/'routes.env', tokens)
    return {**values, **tokens}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('--routes', type=Path, help='工作台导出的路由文件')
    parser.add_argument('--namespace', default='docpilot-lab')
    parser.add_argument('--extend-from', type=Path, help='现有已核验的 frozen 目录，仅追加路由')
    args = parser.parse_args()
    if args.extend_from and not args.routes:
        parser.error('--extend-from 需要 --routes')
    prepare(args.directory, args.namespace, routes=args.routes, extend_from=args.extend_from)

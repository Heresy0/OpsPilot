"""生成全新隔离材料。目录由操作者保护，禁止覆盖和轮换。"""
import hashlib
from pathlib import Path
import secrets
import shutil
import sys


def prepare(directory, namespace='docpilot-lab'):
    directory.mkdir(mode=0o700)
    values = {name: secrets.token_hex(32) for name in (
        'PG_PASSWORD', 'REDIS_PASSWORD', 'DP_ALERT_TOKEN', 'DP_ALERT_READ_TOKEN',
        'DP_BRIDGE_TOKEN', 'DP_RETRY_TOKEN', 'DP_DEPLOYMENT_TOKEN', 'DP_DEPLOYMENT_READ_TOKEN')}
    values.update(PRIVATE_DIR=directory.resolve().as_posix(), REDIS_NAMESPACE=namespace)
    verifier = hashlib.sha256(values['REDIS_PASSWORD'].encode()).hexdigest()
    (directory/'redis.acl').write_text(
        'user default off\n'
        f'user opspilot on #{verifier} ~ops:v11:stats:* ~ops:v11:dispatch:{namespace}:*:observe '
        '-@all +ping +hello +eval +get +set +mget +hmget +hset +hincrby +expire +time\n',
        encoding='ascii', newline='\n')
    for name in ('routes.json', 'events.json'):
        shutil.copyfile(Path(__file__).with_name(name), directory/name)
    # 父目录仅宿主机管理账号可进入。容器只挂载所需单个文件。
    if sys.platform != 'win32':
        for name in ('routes.json', 'events.json', 'redis.acl'):
            (directory/name).chmod(0o444)
    path = directory/'cloud.env'
    path.write_text(''.join(f'{k}={v}\n' for k, v in values.items()), encoding='utf-8')
    path.chmod(0o600)
    return values


if __name__ == '__main__':
    prepare(Path(sys.argv[1]))

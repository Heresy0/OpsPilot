"""只启动本次创建的进程与测试库，不读取站点配置或现有数据库地址。"""
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
import platform
from pathlib import Path
import secrets
import shutil
import subprocess
from tempfile import TemporaryDirectory

import psycopg

from scripts.check_v12_upgrade import BASELINE, build_v11
from scripts.rehearse_v1 import ROOT, port, save
from scripts.v11.lab import FLAGS, Lab, PG_POOL, build, clean_env, resources

COHORTS = ('v11', 'off', 'active')
SETTINGS = dict(OPSPILOT_ALERT_BATCH_WRITE='true', OPSPILOT_DISPATCH_WORKERS='4',
                OPSPILOT_DISPATCH_PER_ROUTE='3', OPSPILOT_HOTSPOT_MODE='off',
                GOMAXPROCS='4', PYTHONDONTWRITEBYTECODE='1')


def stamp():
    return datetime.now(timezone.utc).isoformat()


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def manifest():
    """Pin the actual inputs, including local code changes before the stage commit."""
    files = {}
    for folder in ('app', 'control', 'scripts/v12', 'front/agent_front/src'):
        for path in sorted((ROOT / folder).rglob('*')):
            if path.suffix in {'.go', '.mod', '.sum', '.py', '.sql', '.vue', '.ts', '.css'}:
                files[path.relative_to(ROOT).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    for name in ('scripts/rehearse_v1.py', 'scripts/v11/ui.py', 'scripts/rehearse_v12.py', 'scripts/rehearse_v11.py', 'scripts/check_v12_upgrade.py',
                 'scripts/v11/lab.py', 'scripts/v11/checks.py', 'scripts/v11/replay.py', 'scripts/opspilot.py'):
        files[name] = hashlib.sha256((ROOT/name).read_bytes()).hexdigest()
    runtime = {name: digest for name, digest in files.items() if name.startswith(('app/', 'control/'))
               and not name.endswith('_test.go')}
    return dict(runtime_sha256=fingerprint(runtime), head=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
                baseline=BASELINE, source_sha256=fingerprint(files), sources=files)


def policy(mode='threshold', *, rules=('WorkerDown',), name='worker', revision=1, window=300, minimum=2):
    row = dict(policy=name, revision=revision, rules=list(rules), ticket_mode=mode, window_seconds=window)
    if mode == 'threshold':
        row.update(min_active_instances=minimum, on_expiry='ticket_if_active')
    return row


def rules(lab, policies=None, *, extra=()):
    config = dict(routes=[dict(source='qa-worker', service='worker', environment='staging',
                               policies=policies if policies is not None else [policy()]), *extra])
    path = lab.home/'event-rules.json'
    save(path, config)
    lab.env.update(OPSPILOT_EVENT_MODE='active', OPSPILOT_EVENT_RULES_FILE=str(path))


class PortablePG:
    """One owned cluster. Cold copies only after this instance has cleanly stopped."""
    def __init__(self, bin_dir, home, source=None):
        self.folder = Path(bin_dir).resolve(strict=True)
        suffix = '.exe' if os.name == 'nt' else ''
        init, self.ctl, postgres = [self.folder/(name+suffix) for name in ('initdb', 'pg_ctl', 'postgres')]
        if not all(x.is_file() for x in (init, self.ctl, postgres)):
            raise ValueError('请指定含 initdb、pg_ctl 和 postgres 的工具目录。')
        self.home, self.data, self.address = home, home/'data', port()
        self.password = secrets.token_hex(24) if source is None else source[1]
        self.dsn = f'postgresql://postgres:{self.password}@127.0.0.1:{self.address}/'
        if source is not None:
            shutil.copytree(source[0], self.data)
        else:
            key = home/'password'
            key.write_text(self.password+'\n', encoding='ascii')
            self.launch(init, '-D', self.data, '-U', 'postgres', '-A', 'scram-sha-256', '--encoding=UTF8',
                        '--locale=C', '--pwfile='+str(key))
            key.unlink()

    def launch(self, *args):
        env = dict(clean_env(), PATH=str(self.folder)+os.pathsep+os.environ['PATH'])
        with (self.home/'pg.log').open('ab') as output:
            subprocess.run(args, env=env, check=True, timeout=60, stdout=output, stderr=subprocess.STDOUT,
                           creationflags=FLAGS)

    def start(self):
        options = (f'-h 127.0.0.1 -p {self.address} -c track_commit_timestamp=on -c shared_buffers=64MB '
                   '-c max_connections=88 -c max_parallel_workers=2 -c jit=off')
        self.launch(self.ctl, '-D', self.data, '-o', options, '-w', '-t', '40',
                    '-l', self.home/'server.log', 'start')
        with psycopg.connect(self.dsn+'postgres', connect_timeout=3) as db:
            if Path(db.execute('SHOW data_directory').fetchone()[0]).resolve() != self.data.resolve():
                raise RuntimeError('临时数据库路径不匹配。')

    def stop(self):
        if (self.data/'postmaster.pid').exists():
            self.launch(self.ctl, '-D', self.data, '-m', 'fast', '-w', 'stop')

    def cold_copy(self, target):
        self.stop()
        try:
            if any((self.data/'pg_tblspc').iterdir()) or (self.data/'postmaster.pid').exists():
                raise RuntimeError('备份仅允许本轮已停机且不含外部表空间的临时集群。')
            shutil.copytree(self.data, target)
            return target, self.password
        finally:
            self.start()


@contextmanager
def portable(bin_dir, source=None):
    with TemporaryDirectory(dir=ROOT/'tmp', prefix='qa-v12-pg-') as temp:
        instance = PortablePG(bin_dir, Path(temp), source)
        try:
            instance.start()
            yield instance, instance.dsn, None
        finally:
            instance.stop()


@contextmanager
def cluster(args, cache):
    with ExitStack() as stack:
        if args.pg_bin and (not cache or args.redis_server):
            pg, dsn, redis = stack.enter_context(portable(args.pg_bin))
            if cache:
                from .cache import local_cache
                redis = stack.enter_context(local_cache(args.redis_server))
            yield pg, dsn, redis
        else:
            yield stack.enter_context(resources(cache))


class TrialLab(Lab):
    def start_go(self, extra=None, url=None):
        # Keep each restart's rules and registered scopes, excluding credentials and DSNs.
        conf = {**self.env, **(extra or {})}
        settings = {key: conf[key] for key in (*SETTINGS, 'OPSPILOT_EVENT_MODE',
                    'OPSPILOT_DISPATCH_RATE', 'OPSPILOT_DISPATCH_STORM_RATE',
                    'OPSPILOT_DISPATCH_LOCAL_RATE', 'OPSPILOT_DISPATCH_BURST') if key in conf}
        enabled = settings.get('OPSPILOT_EVENT_MODE') == 'active'
        policies = json.loads(Path(conf['OPSPILOT_EVENT_RULES_FILE']).read_bytes()) if enabled else None
        routes = json.loads((self.home/'routes.json').read_bytes())['routes']
        scopes = [{key: row[key] for key in ('source', 'tenant_id', 'owner', 'service', 'environment',
                   'version', 'rules', 'previous_versions') if key in row} for row in routes]
        entry = dict(started=stamp(), baseline=(self.exe.parent/'app').is_dir(), settings=settings,
                     scopes=scopes, rules=policies)
        path = self.out/'starts.json'
        history = json.loads(path.read_bytes()) if path.exists() else []
        save(path, [*history, entry])
        if policies:
            save(self.out/'event-rules.json', policies)
        return super().start_go(extra, url)


class Suite:
    def __init__(self, stack, out, args, need_v11):
        self.out, self.args = out, args
        (ROOT/'tmp').mkdir(exist_ok=True)
        home = Path(stack.enter_context(TemporaryDirectory(dir=ROOT/'tmp', prefix='qa-v12-')))
        self.current = build(home, out)
        self.previous = build_v11(home/'v11') if need_v11 else None
        self.servers = None
        self.versions = {}
        save(out/'build.json', dict(platform=platform.system(), machine=platform.machine(), cpus=os.cpu_count(),
             python=platform.python_version(), psycopg=psycopg.__version__,
             go=subprocess.check_output(['go', 'version'], text=True).strip(),
             current=hashlib.sha256(self.current.read_bytes()).hexdigest(),
             baseline=hashlib.sha256(self.previous.read_bytes()).hexdigest() if self.previous else None))

    @contextmanager
    def server(self, *, cache=False):
        if self.servers is not None:
            raise RuntimeError('another server is in use')
        with cluster(self.args, cache) as servers:
            self.servers = servers
            try:
                with psycopg.connect(servers[1]+'postgres') as db:
                    self.versions = dict(postgres=db.execute('SHOW server_version').fetchone()[0],
                        clock=db.execute('SHOW track_commit_timestamp').fetchone()[0],
                        cluster='portable' if isinstance(servers[0], PortablePG) else 'docker', cache=bool(servers[2]))
                yield
            finally:
                self.servers = None

    @contextmanager
    def trial(self, name, cohort='active', **options):
        if cohort not in COHORTS or self.servers is None:
            raise ValueError('unknown cohort or no temporary cluster')
        out = self.out/name
        out.mkdir(parents=True)
        settings = {**SETTINGS, **options}
        if cohort == 'off':
            settings['OPSPILOT_EVENT_MODE'] = 'off'
        with ExitStack() as stack:
            lab = TrialLab(stack, self.servers, self.previous if cohort == 'v11' else self.current, out, settings)
            if lab.cache:
                lab.env['OPSPILOT_REDIS_URL'] = f'redis://127.0.0.1:{lab.cache[1]}/15'
            if cohort == 'active':
                rules(lab)
            if (lab.env['OPSPILOT_DRILL'] != 'offline' or lab.env['MODEL_API_KEY'] != 'offline-only'
                    or lab.env['MODEL_BASE_URL'] != 'http://127.0.0.1:9'):
                raise RuntimeError('只允许离线脚本模型。')
            save(out/'config.json', dict(cohort=cohort, settings=settings, pg_pool=PG_POOL,
                seed=self.args.seed, engine=self.versions, started=stamp(), model='isolated-scripted'))
            yield lab

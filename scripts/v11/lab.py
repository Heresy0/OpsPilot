"""Own all processes/ports used by a V1.1 trial. Never accept database or HTTP endpoints."""
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import secrets
import subprocess as sp
import sys
import tarfile
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
import time
from urllib.parse import urlsplit

import httpx
import psycopg
from psycopg import sql

from scripts.rehearse_v1 import ROOT, SCRIPTS, configure, docker, port, save, wait
from .replay import OWNERS, instant, reconcile

PG_IMAGE = 'postgres:16-alpine'
REDIS_IMAGE = 'redis:8.2.10-alpine'
BASELINE = '9aaee1d'
PG_POOL = 16
FLAGS = getattr(sp, 'CREATE_NO_WINDOW', 0)


def claim_sql(base: Path) -> str:
    # Read the SQL sent by pgx after sqlc expands named parameters. Older
    # baselines embed the statement directly in the store.
    postgres = base / 'control/internal/postgres'
    for source, name in (
        (postgres / 'db/claim.sql.go', 'claimJob'),
        (postgres / 'dispatch.go', 'claimJobSQL'),
        (base / 'control/store.go', 'claimJobSQL'),
    ):
        if source.is_file():
            text = source.read_text(encoding='utf-8')
            return text.split(f'const {name} = `', 1)[1].split('`', 1)[0]
    raise FileNotFoundError('找不到派发领取语句')


def clean_env():
    # No inherited DSNs, provider credentials, local site paths, Redis or model overrides.
    keep = {'SYSTEMROOT', 'WINDIR', 'PATH', 'PATHEXT', 'TEMP', 'TMP', 'HOME', 'LANG',
            'USERPROFILE', 'HOMEDRIVE', 'HOMEPATH', 'USERNAME', 'LOCALAPPDATA', 'APPDATA',
            'PROGRAMDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)', 'COMSPEC', 'GOPATH',
            'GOCACHE', 'GOMODCACHE', 'GOROOT', 'DOCKER_CONTEXT', 'DOCKER_CONFIG'}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    env.update(PYTHONPATH=os.pathsep.join([str(ROOT/'app'), str(ROOT)]), PYTHONUTF8='1',
               OPSPILOT_DB_CONTAINER='', OPSPILOT_QUEUE='1', INCIDENT_WORKER_RULE='',
               CONFIG_PATH=str(ROOT/'config.json'))
    return env


def build(home, out, baseline=False):
    folder = ROOT / 'control'
    if baseline:
        # Pin both sides of the HTTP bridge without switching the user's checkout.
        data = sp.check_output(['git', 'archive', BASELINE, 'control', 'app', 'scripts/opspilot.py',
                                'config.json'], cwd=ROOT)
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            archive.extractall(home, filter='data')
        folder = home / 'control'
        (home/'front/agent_front/dist').mkdir(parents=True)
    exe = home / 'receiver.exe'
    with (out / 'build.log').open('wb') as log:
        sp.run(['go', '-C', str(folder), 'build', '-o', str(exe), '.'],
               stdout=log, stderr=sp.STDOUT, check=True, cwd=ROOT)
    return exe


def start_container(stack, image, internal, env, *options, command=()):
    address = port()
    cid = docker('run', '--pull', 'never', '-d', '--label', 'opspilot.qa=v11',
                 '--memory', '512m', '--cpus', '2', '-p', f'127.0.0.1:{address}:{internal}',
                 *options, image, *command, env=env)
    stack.callback(docker, 'rm', '-f', '-v', cid, env=env)
    return cid, address


@contextmanager
def resources(redis, profile=False):
    """Share only the disposable database server between trials, not data."""
    with ExitStack() as stack:
        env = clean_env()
        # A loopback publication binds to the daemon's host, which can be a
        # remote machine if the operator changed their Docker CLI context.
        engine = docker('context', 'inspect', '--format', '{{ (index .Endpoints "docker").Host }}', env=env)
        target = urlsplit(engine)
        if not (engine.startswith(('npipe:////./pipe/', 'unix:///')) or
                (target.scheme == 'tcp' and target.hostname in {'127.0.0.1', '::1', 'localhost'})):
            raise RuntimeError('当前 Docker 上下文指向外部主机，已停止隔离演练。')
        secret = secrets.token_hex(24)
        options = ['-c', 'track_commit_timestamp=on', '-c', 'shared_buffers=64MB']
        if profile:
            options += ['-c', 'session_preload_libraries=auto_explain',
                        '-c', 'auto_explain.log_min_duration=100ms', '-c', 'auto_explain.log_analyze=on',
                        '-c', 'auto_explain.log_timing=off', '-c', 'auto_explain.log_format=json']
        pg, pgport = start_container(stack, PG_IMAGE, 5432, dict(env, POSTGRES_PASSWORD=secret),
                                     '-e', 'POSTGRES_PASSWORD',
                                     command=options)
        dsn = f'postgresql://postgres:{secret}@127.0.0.1:{pgport}/'
        with wait('trial postgres', lambda: psycopg.connect(dsn+'postgres', connect_timeout=2)):
            pass
        cache = None
        if redis:
            cache = start_container(stack, REDIS_IMAGE, 6379, env, command=(
                'redis-server', '--save', '', '--appendonly', 'no', '--maxmemory', '128mb'))
        yield pg, dsn, cache


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=12)
        except sp.TimeoutExpired:
            proc.kill()
            proc.wait()


class Bridge:
    """Either a fixed-delay sink or a fault proxy to this lab's real workbench."""
    def __init__(self, lab, delay_ms=None):
        self.receipts, self.received_at, self.attempts = {}, {}, []
        self.mode = 'ok'
        self.blocked, self.resume = Event(), Event()
        state, lock = self, Lock()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def handle(self):
                try:
                    super().handle()
                except ConnectionResetError:
                    # The disposable receiver may be terminated mid-keepalive.
                    pass

            def log_message(self, *args):
                pass

            def do_GET(self):
                # S9 holds one real admission check until recovery is committed.
                # Only the operator's scoped read header can reach the receiver.
                auth = self.headers.get('Authorization')
                if not self.path.startswith('/internal/v1/alerts?') or auth not in {
                        lab.bearer(name, 'ALERT_READ')['Authorization'] for name in OWNERS}:
                    return self.send_error(403)
                state.blocked.set()
                if not state.resume.wait(4):
                    return self.send_error(503)
                result = lab.client.get(lab.go+self.path, headers={'Authorization': auth})
                self.send_response(result.status_code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(result.content)))
                self.end_headers()
                self.wfile.write(result.content)

            def do_PUT(self):
                size = int(self.headers.get('Content-Length', 0))
                if not self.path.startswith('/internal/v1/alert-incidents/') or not 0 < size <= 8192:
                    return self.send_error(400)
                raw = self.rfile.read(size)
                body = json.loads(raw)
                service = body['service']
                if service not in OWNERS or self.headers.get('Authorization') != lab.bearer(
                        service, 'BRIDGE')['Authorization']:
                    return self.send_error(403)
                job = self.path.rsplit('/', 1)[1]
                with lock:
                    mode = state.mode
                    state.attempts.append((job, mode, time.time()))
                    state.mode = 'ok'
                if mode == 'reject':
                    return self.send_error(422)
                if mode == 'block':
                    state.blocked.set()
                    state.resume.wait(60)
                    self.close_connection = True
                    return
                if delay_ms is not None:
                    time.sleep(delay_ms/1000)
                    with lock:
                        state.received_at.setdefault(job, time.perf_counter())
                        state.receipts[job] = ('qa', OWNERS[service], service, body['environment'],
                                               body['fingerprint'], *instant(body['starts_at']))
                    answer = json.dumps({'incident_id': job}).encode()
                    status = 200
                else:
                    r = lab.client.put(lab.web+self.path, json=body, headers=lab.bearer(service, 'BRIDGE'))
                    if r.is_success and mode == 'hold_receipt':
                        # T01 stops the old receiver with a committed but unconfirmed ticket.
                        state.blocked.set()
                        state.resume.wait(60)
                        self.close_connection = True
                        return
                    if r.is_success and mode == 'drop':
                        self.close_connection = True
                        return
                    status, answer = r.status_code, r.content
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

        server = ThreadingHTTPServer(('127.0.0.1', port()), Handler)
        self.url = f'http://127.0.0.1:{server.server_port}'
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        lab.stack.callback(server.server_close)
        lab.stack.callback(server.shutdown)
        lab.stack.callback(self.resume.set)


class Lab:
    def __init__(self, stack, servers, exe, out, settings):
        self.stack, self.exe, self.out = stack, exe, out
        self.pg, self.dsn, self.cache = servers
        home = Path(stack.enter_context(TemporaryDirectory(dir=ROOT/'tmp', prefix='qa-v11-')))
        self.home = home
        env = self.env = clean_env()
        self.client = stack.enter_context(httpx.Client(trust_env=False, timeout=15))
        self.web, self.go = [f'http://127.0.0.1:{port()}' for _ in range(2)]
        self.headers = configure(home, env, self.web, self.go, 'http://127.0.0.1:1', False)
        self.prefix = {'worker': 'QA_WORKER_', 'checkout': 'QA_API_'}
        self.scope = secrets.token_hex(6)
        # Unconditionally disable all automatic model work during stress. S9 uses
        # separate, scripted admission tests. The bridge still records skip reasons.
        save(home/'policies.json', [])
        env['INCIDENT_LOG_DIR'] = str(home/'logs')
        with self.admin() as conn:
            for key, db in [('OPSPILOT_CONTROL_DSN', 'control'), ('POSTGRES_DSN', 'incident')]:
                name = f'{db}_{self.scope}_test'
                conn.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
                env[key] = self.dsn + name
        if self.cache:
            env.update(OPSPILOT_REDIS_URL=f'redis://127.0.0.1:{self.cache[1]}/0',
                       OPSPILOT_REDIS_NAMESPACE='qa-'+self.scope)
        env.update(settings)
        self.processes = []
        self.backend = None
        self.stack.callback(self.close)

    def admin(self):
        return psycopg.connect(self.dsn+'postgres', autocommit=True, connect_timeout=3)

    def database(self, db='control'):
        key = 'OPSPILOT_CONTROL_DSN' if db == 'control' else 'POSTGRES_DSN'
        return psycopg.connect(self.env[key], autocommit=True, connect_timeout=3)

    def bearer(self, name, purpose='ALERT'):
        return {'Authorization': 'Bearer '+self.env[self.prefix[name]+purpose+'_TOKEN']}

    def launch(self, label, command, url, env):
        with (self.out/(label+'.log')).open('ab') as log:
            p = sp.Popen(command, cwd=ROOT, env=env, stdout=log, stderr=sp.STDOUT, creationflags=FLAGS)
        self.processes.append(p)
        def ready():
            if p.poll() is not None:
                raise RuntimeError(f'{label} failed; see {label}.log')
            return self.client.get(url+'/readyz').is_success
        wait(label, ready)
        return p

    def start_go(self, extra=None, url=None):
        url = url or self.go
        env = dict(self.env, OPSPILOT_CONTROL_ADDR=url.split('//')[1],
                   OPSPILOT_CONTROL_DSN=self.env['OPSPILOT_CONTROL_DSN']+f'?pool_max_conns={PG_POOL}')
        env.update(extra or {})
        self.receiver = self.launch('go', [str(self.exe)], url, env)
        return self.receiver

    def start_web(self):
        entry, env = SCRIPTS/'opspilot.py', self.env
        if (self.exe.parent/'app').is_dir():
            base = self.exe.parent
            entry = base/'scripts/opspilot.py'
            env = dict(env, CONFIG_PATH=str(base/'config.json'),
                       PYTHONPATH=os.pathsep.join([str(base/'app'), str(base)]))
        self.backend = self.launch('web', [sys.executable, str(entry), 'serve'], self.web, env)
        return self.backend

    def watch_commits(self):
        """Timestamp commit notifications on the sender's monotonic clock.

        This trigger lives only in the disposable incident database. A wall clock
        correction in Docker must not turn a real queue delay into a negative one.
        """
        conn = self.stack.enter_context(self.database('incident'))
        conn.execute("""
            CREATE FUNCTION qa_notify_commit() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                PERFORM pg_notify('qa_ticket', NEW.id::text);
                RETURN NEW;
            END $$;
            CREATE TRIGGER qa_commit AFTER INSERT ON incidents
                FOR EACH ROW EXECUTE FUNCTION qa_notify_commit();
            LISTEN qa_ticket
        """)
        received, done = {}, Event()

        def observe():
            while not done.is_set():
                for message in conn.notifies(timeout=.2):
                    received.setdefault(message.payload, time.perf_counter())

        listener = Thread(target=observe, name='qa-commit-listener', daemon=True)
        listener.start()
        self.stack.callback(listener.join)
        self.stack.callback(done.set)
        return received

    def post(self, name, items, url=None):
        return self.client.post((url or self.go)+'/api/v1/webhooks/alertmanager',
                                headers=self.bearer(name), json={'alerts': items})

    def get(self, name, path):
        return self.client.get(self.web+'/api/v1/'+path, headers=self.headers[name])

    def drain(self, timeout):
        deadline, samples, slow = time.monotonic() + timeout, [], []
        with self.database() as conn:
            while True:
                states = dict(conn.execute(
                    "SELECT state, count(*) FROM opspilot_control.incident_jobs GROUP BY state").fetchall())
                samples.append({'time': time.time(), **states})
                if len(slow) < 120:
                    # Record categories only, not SQL, SQL parameters or credentials.
                    for row in conn.execute("""SELECT datname,wait_event_type,wait_event,
                           round(extract(epoch FROM clock_timestamp()-query_start)::numeric,3),
                           CASE WHEN query LIKE '%next_job AS (%' OR query LIKE '%pending AS (%' THEN 'claim'
                                WHEN query LIKE '-- name: Dispatchable %'
                                  OR query LIKE '%SELECT EXISTS%opspilot_control.incident_jobs%' THEN 'ready'
                                WHEN query LIKE '%UPDATE opspilot_control.incident_jobs%' THEN 'finish'
                                WHEN query LIKE '%INSERT INTO opspilot_control.alerts%' THEN 'ingest'
                                ELSE 'other' END
                         FROM pg_stat_activity WHERE state='active' AND pid<>pg_backend_pid()
                           AND query_start < clock_timestamp()-interval '250 milliseconds'""").fetchall():
                        slow.append((time.time(),*row))
                    if slow and not (self.out/'claim-plan.json').exists():
                        # EXPLAIN only, never execute or claim from the sampler.
                        base = self.exe.parent if (self.exe.parent/'control').is_dir() else ROOT
                        claim = claim_sql(base)
                        with conn.transaction():
                            conn.execute('SET LOCAL plan_cache_mode=force_generic_plan')
                            conn.execute('PREPARE qa_claim AS '+claim)
                            plan = conn.execute("""EXPLAIN (FORMAT JSON) EXECUTE
                                qa_claim('qa-worker','worker','staging',45000000)""").fetchone()[0]
                            conn.execute('DEALLOCATE qa_claim')
                            save(self.out/'claim-plan.json',plan)
                if not (states.get('pending') or states.get('running')) or time.monotonic() >= deadline:
                    break
                time.sleep(.25 if len(samples) < 20 else 1)
        save(self.out/'drain.json', samples)
        save(self.out/'slow-database.json', slow)
        return states

    def audit(self, wanted, mock=None):
        with self.database() as conn:
            rows = conn.execute("""
                SELECT a.source, a.service, a.environment, a.fingerprint,
                       to_char(a.starts_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS'),
                       (extract(microseconds from a.starts_at)::int % 1000000)*1000+a.starts_at_ns,
                       a.status, j.id::text, j.state, extract(epoch from a.received_at)::float8,
                       j.attempt, extract(epoch from j.updated_at)::float8
                FROM opspilot_control.alerts a
                LEFT JOIN opspilot_control.incident_jobs j ON j.alert_id=a.id
            """).fetchall()
        if mock is None:
            with self.database('incident') as conn:
                incidents = conn.execute("""
                SELECT id,tenant_id,user_id,document->>'service',document->>'environment',
                       document->>'symptoms',extract(epoch FROM pg_xact_commit_timestamp(xmin))::float8
                FROM incidents
            """).fetchall()
                skips = dict(conn.execute('SELECT reason,count(*) FROM diagnosis_queue GROUP BY reason').fetchall())
        else:
            skips, incidents = {}, []
        actual = [(r[:6], *r[6:9]) for r in rows]
        tickets = {r[0]: (*r[1:5], r[5].split('告警指纹 ')[-1].rstrip('。'),
                          *instant(r[5].split(' 于 ')[-1].split(' 触发')[0])) for r in incidents}
        mismatch = reconcile(wanted, actual, mock.receipts if mock else tickets)
        save(self.out/'diff.json', mismatch)
        commits = {r[0]: r[6] for r in incidents}
        links = [(r[:6], r[7], r[9], commits.get(r[7]), r[10], r[11]) for r in rows]
        save(self.out/'links.json', links)
        jobs = {job for _, _, job, _ in actual if job is not None}
        delivered = {job for _, _, job, state in actual if state == 'completed' and job in tickets}
        return dict(instances=len(actual), new_jobs=len(jobs), tickets=len(tickets), delivered=len(delivered),
                    skips=skips, mismatch=mismatch,
                    dispatch_attempts=sum(r[10] or 0 for r in rows)), links

    def capture_plans(self):
        raw = docker('logs', self.pg, stderr=sp.STDOUT, env=clean_env())
        plans, probes = [], []
        for block in raw.split(' plan:\n')[1:]:
            try:
                result, _ = json.JSONDecoder().raw_decode(block.replace('\n\t','\n').strip())
            except ValueError:
                continue
            query = result.get('Query Text', '')
            if 'Plan' not in result:
                continue
            if 'next_job AS (' in query:
                plans.append(result['Plan'])
            elif query.startswith('-- name: Dispatchable ') or (
                    'SELECT EXISTS' in query and 'opspilot_control.incident_jobs' in query):
                probes.append(result['Plan'])
        save(self.out/'slow-plans.json',plans[:20])
        save(self.out/'slow-readiness-plans.json',probes[:20])

    def stop_web(self):
        if self.backend and self.backend.poll() is None:
            marker = self.home/'stop'
            marker.touch()
            try:
                self.backend.wait(timeout=12)
            except sp.TimeoutExpired:
                stop(self.backend)
            finally:
                marker.unlink(missing_ok=True)

    def close(self):
        for process in reversed(self.processes):
            if process is not self.backend:
                stop(process)
        self.stop_web()
        # Only databases generated on the disposable server, after stopping the children.
        with self.admin() as conn:
            for db in ('control', 'incident'):
                name = f'{db}_{self.scope}_test'
                conn.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(name)))

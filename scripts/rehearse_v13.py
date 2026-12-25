"""V1.3 独立云端项目、SSH 与工作台联调。仅使用本轮生成的凭据和临时数据卷。"""
import argparse
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import secrets
import shutil
import subprocess as sp
import sys
import tempfile
import time

import httpx
import psycopg
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deploy.cloud.prepare import prepare
from scripts import opspilot_tunnel
from scripts.rehearse_v1 import docker, port, save, wait
from benchmarks.alerts.lab import clean_env, stop
from benchmarks.alerts.checks import check

CLOUD = ROOT/'deploy/cloud'
UTC = timezone.utc


def stamp():
    return datetime.now(UTC).isoformat()


def configure(home, doc, env, labels):
    private = home/'private'
    keys = prepare(private)
    env.update(keys, SSH_PORT=str(port()), TICKET_PORT=str(port()), BRIDGE_HOST='10.253.113.5',
               TICKET_PASSWORD=secrets.token_hex(24), BUSINESS_PASSWORD=secrets.token_hex(24))
    for name in ('ssh', 'prom', 'am'):
        (private/name).mkdir()
    key = home/'tunnel_key'
    sp.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)], check=True)
    shutil.copyfile(key.with_suffix('.pub'), private/'ssh/authorized_keys')
    rules = (CLOUD/'sshd.conf').read_text().replace('10.253.113.1:', '10.253.113.5:')
    (private/'ssh/sshd_config').write_text('AuthorizedKeysFile /lab/authorized_keys\nStrictModes no\n'
        'AllowUsers tunnel\nPasswordAuthentication no\nHostKey /etc/ssh/ssh_host_ed25519_key\n'+rules)
    prom = {'scrape_configs': [{'job_name': 'control', 'static_configs': [{'targets': ['opspilot-control:8091']}],
                                'authorization': {'credentials_file': '/run/opspilot/read'}}]}
    if doc:
        src = doc/'deploy/cloud'
        check((src/'VERSION').read_text().strip() == 'v0.2.1', '需要 DocPilot v0.2.1 隔离工作树')
        prom = yaml.safe_load((src/'prometheus.opspilot.yml').read_bytes())
        prom['scrape_configs'] = [job for job in prom['scrape_configs'] if job['job_name'] in ('contract-api', 'opspilot-control')]
        prom['rule_files'] = ['/etc/prometheus/contract-alerts.yml']
        rules = yaml.safe_load((doc/'deploy/monitoring/alerts.yml').read_bytes())
        group, = rules['groups']
        group['rules'] = [r for r in group['rules'] if r['alert'] in ('ContractServiceUnavailable', 'ContractBacklog')]
        if labels:
            prom['scrape_configs'] = prom['scrape_configs'][1:]
            prom['global']['evaluation_interval'] = '2s'
            group['rules'] = [dict(alert='ContractServiceUnavailable', expr='vector(1)',
                                   labels=dict(service=dep, severity='critical')) for dep in ('queue', 'database')]
        (private/'prom/contract-alerts.yml').write_text(yaml.safe_dump(rules))
        shutil.copyfile(src/'alertmanager.opspilot.yml', private/'am/alertmanager.yml')
        (private/'am/write').write_text(keys['DP_ALERT_TOKEN'])
        for name in (() if labels else ('app', 'migrations', 'tests/support')):
            shutil.copytree(doc/'backend'/name, private/'backend'/name, ignore=shutil.ignore_patterns('__pycache__', '.env*'))
        shutil.copyfile(CLOUD/'lab/sample.py', private/'sample.py')
    (private/'prom/prometheus.yml').write_text(yaml.safe_dump(prom))
    (private/'prom/read').write_text(keys['DP_ALERT_READ_TOKEN'])
    return private


class Trial:
    def __init__(self, stack, home, args, report):
        self.home, self.report = home, report
        self.client = stack.enter_context(httpx.Client(trust_env=False, timeout=10))
        project = 'v13-'+secrets.token_hex(6)
        env = self.env = clean_env()
        engine = docker('context', 'inspect', '--format', '{{ (index .Endpoints "docker").Host }}', env=env)
        check(engine.startswith(('npipe:////./pipe/', 'unix:///')), '只允许本地 Docker')
        env.update(MONITOR_NETWORK=project, CONTROL_IMAGE=args.image)
        private = configure(home, args.docpilot, env, args.labels)
        self.base = ['compose', '-p', project, '--env-file', str(private/'cloud.env'),
                     '-f', str(CLOUD/'compose.yaml'), '-f', str(CLOUD/'lab/compose.yaml')]
        self.dc('config', '--quiet')
        network = docker('network', 'create', '--internal', '--subnet', '10.253.113.0/28',
                         '--gateway', '10.253.113.1', project, env=env)
        stack.callback(docker, 'network', 'rm', network, env=env)
        stack.callback(self.dc, 'down', '--volumes', '--timeout', '4')
        self.dc('run', '--rm', '--no-deps', 'control', '--check-config')
        services = ['control', 'redis', 'tickets', 'prometheus', 'tunnel']
        if args.docpilot:
            services.append('contract-alertmanager')
            if not args.labels:
                services.append('api')
        try:
            self.dc('up', '-d', '--pull', 'never', '--wait', '--wait-timeout', '80', *services)
        except sp.CalledProcessError:
            print(self.dc('logs', '--tail=6', *services)[-2500:])
            raise
        host = self.dc('exec', '-T', 'tunnel', 'cat', '/etc/ssh/ssh_host_ed25519_key.pub')
        (home/'known_hosts').write_text('[127.0.0.1]:'+env['SSH_PORT']+' '+host+'\n')
        web, control, prom = port(), port(), port()
        self.web, self.go, self.prom = [f'http://127.0.0.1:{p}' for p in (web, control, prom)]
        ticket = secrets.token_hex(32)
        self.operator = {'Authorization': 'Bearer '+ticket}
        save(home/'auth.json', dict(principals=[dict(tenant_id='lab', user_id='operator', role='operator',
             token_sha256=hashlib.sha256(ticket.encode()).hexdigest())]))
        body = (CLOUD/'services.json').read_text(encoding='utf-8').replace(':18092', ':'+str(control)).replace(':19094', ':'+str(prom))
        (home/'services.json').write_text(body, encoding='utf-8')
        local = clean_env()
        self.dsn = f"postgresql://postgres:{env['TICKET_PASSWORD']}@127.0.0.1:{env['TICKET_PORT']}/incident_test"
        local.update(OPSPILOT_MODE='workbench', OPSPILOT_HOME=str(home), OPSPILOT_PORT=str(web),
            OPSPILOT_CONTROL_ADDR=f'127.0.0.1:{control}', OPSPILOT_PROM_PORT=str(prom), OPSPILOT_DRILL='offline',
            OPSPILOT_SSH_HOST='127.0.0.1', OPSPILOT_SSH_PORT=env['SSH_PORT'], OPSPILOT_GATEWAY=env['BRIDGE_HOST'],
            OPSPILOT_ROUTES_FILE=str(private/'routes.json'), INCIDENT_SERVICES_FILE=str(home/'services.json'),
            INCIDENT_AUTH_FILE=str(home/'auth.json'), POSTGRES_DSN=self.dsn, MODEL_API_KEY='offline-only',
            MODEL_BASE_URL='http://127.0.0.1:9', MODEL='isolated-scripted', CONFIG_PATH=str(home/'config.json'))
        for kind in ('ALERT_READ', 'BRIDGE', 'RETRY', 'DEPLOYMENT_READ'):
            name = 'DP_'+kind+'_TOKEN'
            local[name] = env[name]
        ssh = opspilot_tunnel.command(home, web, local['OPSPILOT_CONTROL_ADDR'], prom, local)
        denial = sp.run([*ssh[:ssh.index('-L')], '-W', '10.253.113.3:9091', ssh[-1]], env=clean_env(),
                        input=b'', capture_output=True, timeout=15)
        check(denial.returncode and b'administratively prohibited' in denial.stderr, 'SSH 未拒绝登记范围外目标')
        launcher = [sys.executable, 'scripts/opspilot.py']
        proc = sp.Popen([*launcher, 'up'], cwd=ROOT, env=local)
        stack.callback(stop, proc)
        stack.callback(sp.run, [*launcher, 'down'], cwd=ROOT, env=local, timeout=45)
        def ready():
            check(proc.poll() is None, '工作台退出')
            return self.client.get(self.web+'/readyz').is_success and self.client.get(self.go+'/readyz').is_success
        try:
            wait('三条转发', ready, 22)
            wait('监控', lambda: self.client.get(self.prom+'/-/ready').is_success)
        except Exception:
            print(self.dc('logs', '--tail=12', 'tunnel', 'control'), flush=True)
            for name in ('web.log', 'tunnel.log', 'status.json'):
                if (home/name).exists():
                    print((home/name).read_text(errors='replace')[-750:])
            raise
        self.record('A', unauthorized_forward='denied', cloud=self.client.get(self.go+'/readyz').json(),
                    image=self.dc('images', '-q', 'control'), schema=self.sql('select max(version) from schema_versions'))

    def dc(self, *args):
        return docker(*self.base, *args, env=self.env)

    def sql(self, query, db='opspilot_control'):
        return self.dc('exec', '-T', 'postgres', 'psql', '-XAtq', '-v', 'ON_ERROR_STOP=1', '-U', 'opspilot',
                       '-d', db, '-c', 'set search_path=opspilot_control,public; '+query)

    def tickets(self, sql='select id from incidents', dsn=None):
        with psycopg.connect(dsn or self.dsn) as db:
            return sorted(str(row[0]) for row in db.execute(sql))

    def record(self, key, **values):
        self.report['checks'][key] = dict(time=stamp(), **values)
        save(Path(self.report['out'])/'summary.json', self.report)
        print(key, values, flush=True)

    def headers(self, key):
        return {'Authorization': 'Bearer '+self.env['DP_'+key+'_TOKEN']}

    def send(self, items, status=202, ignored=0):
        r = self.client.post(self.go+'/api/v1/webhooks/alertmanager', headers=self.headers('ALERT'),
                             json={'alerts': items})
        check(r.status_code == status, f'接收 HTTP {r.status_code}')
        if status == 202:
            check(r.json() == dict(accepted=len(items)-ignored, ignored=ignored, truncated=0), '接收计数不符')

    def drain(self, count, timeout=45):
        def done():
            ids = self.sql("select id from incident_jobs where state='completed' order by id").splitlines()
            return ids if len(ids) == count and ids == self.tickets() else None
        return wait('两库对账', done, timeout)

    def sample(self, action):
        return self.dc('exec', '-T', '-e', 'PYTHONPATH=/app', 'api', 'python', '/sample.py', action)


def alert(index, name='ContractServiceUnavailable'):
    return dict(labels=dict(alertname=name, service='docpilot', environment='staging', severity='warning'),
                startsAt=stamp(), fingerprint='lab'+str(index), status='firing')


def resolved(item):
    return dict(item, endsAt=stamp(), status='resolved')


def business(t, browser):
    def online():
        data = t.client.get(t.prom+'/api/v1/query', params={'query': 'up{job="contract-api"}'}).json()
        return [v['value'][1] for v in data['data']['result']] == ['1']

    def status(rule, state):
        return t.sql(f"select count(*) from alerts where name='{rule}' and status='{state}'") == '1'

    def wait_rule(rule, state, timeout):
        end = time.monotonic()+timeout
        while time.monotonic() < end:
            t.dc('exec', '-T', 'control', '/control', '--healthcheck')
            if status(rule, state):
                row = t.sql(f"select starts_at,received_at,updated_at from alerts where name='{rule}'")
                start, received, updated = row.split('|')
                t.record(rule+'-'+state, ready=True, starts_at=start, received_at=received, updated_at=updated)
                return
            time.sleep(4)
        raise RuntimeError(f'规则未达到 {rule} {state}')

    def db(*cmd):
        return t.dc('exec', '-T', '-u', 'postgres', 'business-db', *cmd)

    wait('API 采集', online, 65)
    check(t.sql('select count(*) from alerts') == '0', '已有告警')
    check(t.sample('enqueue') == 'queued', '合成合同未入队')
    check(t.sample('consume') == 'succeeded', '样本消费失败')
    disconnected = t.home/'interrupt-tunnel'
    disconnected.touch()
    wait('SSH 断开', lambda: 'tunnel' in json.loads((t.home/'status.json').read_bytes())['unavailable'])
    started = time.monotonic()
    t.record('offline', tickets=len(t.tickets()), database=db('pg_isready', '-U', 'postgres'))
    try:
        db('touch', '/tmp/hold')
        db('sh', '-ec', 'pg_ctl -D "$PGDATA" stop -m fast -w')
        t.record('injected', database='stopped')
        wait_rule('ContractServiceUnavailable', 'firing', 145)
    finally:
        db('rm', '-f', '/tmp/hold')
    time.sleep(4)
    t.record('restored', database=db('pg_isready', '-U', 'postgres'))
    wait_rule('ContractServiceUnavailable', 'resolved', 130)
    check(t.sample('enqueue') == 'queued', '合成任务未入队')
    t.record('T02', source='DocPilot /metrics → Prometheus → Alertmanager', database='ready')
    try:
        wait_rule('ContractBacklog', 'firing', 335)
        ids = t.sql("select id from incident_jobs where state in ('pending','running') order by id").splitlines()
        check(len(ids) == 2 and not t.tickets(), '离线状态不符')
        elapsed = time.monotonic()-started
        check(elapsed >= 300, '离线不足 5 分钟')
        disconnected.unlink()
        start = time.monotonic()
        check(t.drain(2, 120) == ids and not t.tickets('select 1 from research_runs'), '补交错单或启动自动诊断')
        t.record('T05', offline_seconds=round(elapsed, 1), delivered_seconds=round(time.monotonic()-start, 1),
                 ids=ids, automatic=0, pending_offline=2, new_offline=0,
                 receipts=t.sql("select id,updated_at from incident_jobs order by id").splitlines(),
                 tickets=t.tickets("select id || '|' || created_at from incidents"))
    finally:
        check(t.sample('consume') == 'succeeded', '业务验证失败')
    wait_rule('ContractBacklog', 'resolved', 120)
    check(online(), '抓取未恢复')
    t.record('T03', sample='succeeded', mode='paused local DocumentWorker', paid_calls=0)
    iid = t.sql("select id from incident_jobs where trigger_name='ContractServiceUnavailable'")
    path, run, report, current = diagnose(t, iid, 'database')
    if browser:
        view_report(t, current, database=True)
    t.client.post(path+'/resolution', headers=t.operator, json=dict(
        request_key='db-resolve', run_id=run, revision=current['revision'],
        confirmed_cause='隔离业务库由演练程序 pg_ctl 停止，独立核对容器运行记录和 pg_isready。',
        resolution='业务库已就绪，API 抓取恢复，合成合同任务处理成功。')).raise_for_status()
    check(t.tickets("select id from incidents where business_status='resolved'") == [iid], '业务结案范围错误')
    t.record('T07-database', incident=iid, run=run, browser=browser, closed=True, paid_calls=0)


def smoke(t):
    initial = len(t.tickets())
    prior_runs = t.tickets('select run_id from research_runs')
    recovered = int(t.sql("select count(*) from alerts where status='resolved'"))
    rules = json.loads((CLOUD/'routes.json').read_bytes())['routes'][0]['rules']
    items = [alert(i, name) for i, name in enumerate(rules)]
    check(t.client.get(t.go+'/metrics').status_code == 401, '指标必须鉴权')
    check(t.client.post(t.go+'/api/v1/webhooks/alertmanager', headers=t.headers('RETRY'),
                        json={'alerts': items}).status_code == 401, '错误令牌')
    t.send([dict(items[0], labels=dict(items[0]['labels'], environment='production')),
            dict(items[1], labels={}), dict(items[2], labels=dict(items[2]['labels'], service='other'))], ignored=3)
    t.send([resolved(alert(99))])
    t.send(items)
    t.send(list(map(resolved, items)))
    t.drain(initial+4)
    check(t.sql("select count(*) from alerts where status='resolved'") == str(recovered+5), '恢复先到')
    t.record('T01', firing=4, resolved=5, ignored=3, confirmed=4)
    t.env['EVENT_MODE'] = 'active'
    t.dc('up', '-d', '--no-deps', '--wait', 'control')
    a, b = alert(20, rules[1]), alert(21, rules[2])
    t.send([a]*21)
    t.send([b])
    t.send([resolved(a), resolved(b)])
    t.drain(initial+5)
    check(t.sql("select total_count from events where status='resolved'") == '2'
          and t.tickets('select run_id from research_runs') == prior_runs, '归组错误')
    t.record('T04', firing=22, resolved=2, events=1, confirmed=1, automatic=0)


def evidence(t, browser):
    now = datetime.now(UTC)
    post = t.go+'/api/v1/webhooks/deployments'
    release = dict(service='docpilot', environment='staging', deployment_id='docpilot-lab-release-001',
                   version='v0.2.1', occurred_at=stamp(), url='https://example.org/releases/1')
    rollback = dict(release, deployment_id='docpilot-lab-rollback-002', version='v0.2.0', occurred_at=stamp())
    for body, status in [(release, 202), (release, 202), (dict(release, version='v9'), 409), (rollback, 202)]:
        r = t.client.post(post, headers=t.headers('DEPLOYMENT'), json=body)
        check(r.status_code == status and (status == 409 or r.json()['deployment_id'] == body['deployment_id']),
              '发布回执不匹配')
    for shift, env, status, count in [(0, 'staging', 200, 2), (2, 'staging', 200, 0), (0, 'production', 403, None)]:
        params = dict(service='docpilot', environment=env, start=(now+timedelta(hours=shift-1)).isoformat(),
                      end=(now+timedelta(hours=shift+1)).isoformat())
        r = t.client.get(t.go+'/internal/v1/deployments', headers=t.headers('DEPLOYMENT_READ'), params=params)
        check(r.status_code == status and (count is None or len(r.json()['items']) == count), '发布范围错误')
    iid = t.sql('select id from incident_jobs where event_id is not null')
    path, run, report, current = diagnose(t, iid, 'report')
    ids = {row['payload']['deployment_id'] for row in report['evidence']
           if row['payload'].get('source_type') == 'cicd_deployment'}
    check(ids == {release['deployment_id'], rollback['deployment_id']} and
          all(key in report['final'] for key in ids), '报告缺少发布证据')
    t.record('T12', ids=sorted(ids), conflict=409, outside=0, foreign=403, paid_calls=0)
    if browser:
        view_report(t, current)
    close_event(t, path, run, current, browser)


def diagnose(t, iid, name):
    api = t.web+'/api/v1/'
    path = api+'incidents/'+iid

    def read(url):
        return t.client.get(url, headers=t.operator).raise_for_status().json()

    args = dict(request_key='manual-'+name, execution_mode='live', model_budget=8, tool_budget=12)
    run = t.client.post(path+'/diagnoses', headers=t.operator, json=args).raise_for_status().json()['run_id']
    report = wait('脚本报告', lambda: read(api+'runs/'+run).get('result'), 75)
    save(Path(t.report['out'])/(name+'.json'), report)
    return path, run, report, read(path)


def close_event(t, path, run, current, browser):
    def state():
        return t.client.get(path, headers=t.operator).raise_for_status().json()['business_status']

    body = dict(request_key='resolve-01', run_id=run, revision=current['revision'],
                confirmed_cause='隔离重放，未确认发布与告警的因果关系', resolution='核对合成任务与监控恢复')
    flag = t.home/'interrupt-tunnel'
    flag.touch()
    wait('断开封窗链路', lambda: 'tunnel' in json.loads((t.home/'status.json').read_bytes())['unavailable'])
    try:
        result = t.client.post(path+'/resolution', headers=t.operator, json=body)
        check(result.status_code == 503 and state() != 'resolved', '误结案')
    finally:
        flag.unlink()
    wait('重连', lambda: t.client.get(t.go+'/readyz').is_success)
    t.client.post(path+'/resolution', headers=t.operator, json=body).raise_for_status()
    check(state() == 'resolved', '人工结案失败')
    t.record('T07', blocked=503, closed=True, browser=browser, paid_calls=0, run=run)


def view_report(t, current, database=False):
    from playwright.sync_api import expect, sync_playwright
    from benchmarks.alerts.ui import browser_executable
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=browser_executable(), headless=True)
        ctx = browser.new_context(locale='zh-CN', service_workers='block')
        ctx.route('**/*', lambda route: route.continue_() if route.request.url.startswith(t.web+'/') else route.abort())
        page = ctx.new_page()
        page.set_default_timeout(15000)
        page.goto(t.web+'/')
        page.locator('#access-token').fill(t.operator['Authorization'].split()[1])
        page.locator('form.auth-card button').click()
        if database:
            page.locator('nav a[href="#/alerts"]').click()
            page.locator(f'button[title="{current["id"]}"]').click()
        else:
            page.locator('nav a[href="#/events"]').click()
            page.locator('[data-event-id] a.heading').first.click()
            page.get_by_role('button', name='打开主工单 ↗', exact=True).first.click()
        expect(page.locator('#ticket-editor .ticket-id')).to_have_text(current['id'])
        report = page.locator('#ticket-editor .diagnosis-report')
        expect(report).to_be_visible()
        if not database:
            expect(report).to_contain_text('联合诊断快照')
        report.screenshot(path=str(Path(t.report['out'])/('database.png' if database else 'report.png')))
        browser.close()


def restore(t):
    for service, user, source in [('postgres', 'opspilot', 'opspilot_control'), ('tickets', 'postgres', 'incident_test')]:
        t.dc('exec', '-T', service, 'pg_dump', '-U', user, '-Fc', '-f', '/tmp/backup.dump', source)
        t.dc('exec', '-T', service, 'createdb', '-U', user, 'restore_test')
        t.dc('exec', '-T', service, 'pg_restore', '-U', user, '--exit-on-error', '-d', 'restore_test', '/tmp/backup.dump')
    ids = t.sql("select id from incident_jobs where state='completed' order by id", 'restore_test').splitlines()
    check(ids == t.tickets(dsn=t.dsn.replace('incident_test', 'restore_test')) == t.tickets(), '恢复后差集非空')
    t.record('T08', outage=503, restored=len(ids), differences=0)


def rollback(t):
    dependencies = {name: t.dc('ps', '-q', name) for name in ('postgres', 'redis')}
    prior = t.dc('images', '-q', 'control')
    broken = t.home/'fault.yaml'
    broken.write_text('services:\n  control:\n    environment:\n      OPSPILOT_DISPATCH_WORKERS: "0"\n')
    # 只给候选容器注入启动故障，恢复时核对健康镜像与数据容器的实际 ID。
    try:
        t.dc('-f', str(broken), 'up', '--no-deps', '--wait', '--wait-timeout', '15', 'control')
    except sp.CalledProcessError:
        check(not t.dc('ps', '-q', 'control'), '未进入预期启动故障')
    else:
        raise RuntimeError('错误配置未被阻断')
    finally:
        t.dc('up', '--no-deps', '--wait', 'control')
    check(t.dc('images', '-q', 'control') == prior and
          all(t.dc('ps', '-q', key) == value for key, value in dependencies.items()), '回退错版或依赖重建')
    t.record('T11-config', image=prior, dependencies_unchanged=True)


def extended(t, browser):
    evidence(t, browser)
    count = len(t.tickets())
    bad = dict(service='docpilot', environment='staging', service_version='v0.2.1', alertname='ContractBacklog',
               fingerprint='other', starts_at=stamp(), severity='medium')
    conflict = t.client.put(t.web+'/internal/v1/alert-incidents/'+t.tickets()[0], json=bad, headers=t.headers('BRIDGE'))
    check(conflict.status_code == 409, '同 ID 异载荷未阻断')
    t.record('T06-conflict', status=409)
    rollback(t)
    for mode in ('off', 'observe'):
        t.env.update(HOTSPOT_MODE=mode, EVENT_MODE='off')
        t.dc('up', '-d', '--no-deps', '--wait', 'control')
        items = [alert(i+100) for i in range(18)]
        t.send(items)
        count += len(items)
        t.drain(count)
        metrics = t.client.get(t.go+'/metrics', headers=t.headers('ALERT_READ')).raise_for_status().text
        counters = dict(line.split() for line in metrics.splitlines() if line.startswith('opspilot_dispatch_') and '{' not in line)
        would = int(counters['opspilot_dispatch_would_limit_total'])
        check((would > 0) == (mode == 'observe') and int(counters['opspilot_dispatch_limited_total']) == 0, '配额错误')
        t.record('T09-'+mode, would=would, delayed=0, confirmed=len(items))
    t.dc('stop', 'redis')
    try:
        wait('Redis 降级', lambda: t.client.get(t.go+'/healthz').json()['hotspots'] == 'degraded')
        t.send([alert(200)])
        t.drain(count+1)
    finally:
        t.dc('start', 'redis')
    item = alert(201)
    t.dc('stop', 'postgres')
    try:
        t.send([item], status=503)
    finally:
        t.dc('start', 'postgres')
    wait('控制库恢复', lambda: t.client.get(t.go+'/readyz').is_success)
    t.send([item])
    t.drain(count+2)
    restore(t)
    wait('热点预热', lambda: t.client.get(t.go+'/healthz').json()['hotspots'] == 'ready', 95)
    data = t.client.get(t.go+'/internal/v1/alert-hotspots', headers=t.headers('ALERT_READ'),
                        params=dict(source='docpilot-lab', service='docpilot', environment='staging')).json()
    check(data['quality'] == 'complete' and datetime.fromisoformat(data['window_end']) -
          datetime.fromisoformat(data['window_start']) == timedelta(seconds=60), '缺失热点窗口')
    t.record('T09', degraded_delivery=True, recovered_windows=12)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', default='opspilot-v13-control:lab')
    parser.add_argument('--docpilot', type=Path)
    parser.add_argument('--labels', action='store_true', help='仅用合成依赖验证真实标签处理')
    parser.add_argument('--browser', action='store_true')
    parser.add_argument('--extended', action='store_true')
    args = parser.parse_args()
    if args.labels and not args.docpilot:
        parser.error('--labels 需要 --docpilot')
    if args.browser and not (args.extended or args.docpilot and not args.labels):
        parser.error('--browser 需运行工作台诊断场景')
    out = ROOT/'output'/('opspilot-v13-'+secrets.token_hex(5))
    out.mkdir(parents=True)
    print(out, flush=True)
    report = dict(out=str(out), config_sha256=hashlib.sha256((CLOUD/'compose.yaml').read_bytes()).hexdigest(), started=stamp(), outcome='incomplete', checks={}, image=args.image,
                  head=sp.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip())
    try:
        with ExitStack() as stack:
            home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            t = Trial(stack, home, args, report)
            if args.labels:
                t.drain(2)
                check(t.sql('select count(distinct fingerprint) from alerts') == '2', '依赖指纹碰撞')
                records = json.loads(t.dc('exec', '-T', 'tunnel', 'curl', '-fsS',
                                          'http://10.253.113.4:9093/api/v2/alerts'))
                check({r['labels']['resource_service'] for r in records} == {'queue', 'database'}, '资源标签丢失')
                t.record('D', resources=2, distinct_fingerprints=2)
            elif args.docpilot:
                business(t, args.browser)
            smoke(t)
            if args.extended:
                extended(t, args.browser)
        report.update(outcome='passed', cleaned=True)
    except Exception as error:
        report.update(outcome='failed', error=type(error).__name__)
        raise
    finally:
        report.update(finished=stamp())
        save(out/'summary.json', report)


if __name__ == '__main__':
    main()

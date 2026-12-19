"""Fault injection is confined to disposable resources created by v11_lab."""
import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import shutil
import subprocess as sp
import sys
import time

import aiohttp

from scripts.rehearse_v1 import ROOT, docker, port, save, wait
from scripts.v11_lab import BASELINE, Bridge, clean_env, stop
from scripts.v11_replay import alert, expected, relay_replay


def check(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def resolved(item):
    return dict(item, status='resolved', endsAt='2026-01-01T00:02:01.000000001Z')


def state(lab, item):
    with lab.database() as conn:
        return conn.execute("""SELECT a.id::text, j.id::text, j.state, j.attempt, j.last_error
            FROM opspilot_control.alerts a JOIN opspilot_control.incident_jobs j ON j.alert_id=a.id
            WHERE a.fingerprint=%s AND a.service=%s""",
            (item['fingerprint'], item['labels']['service'])).fetchone()


def retry(lab, name, aid):
    return lab.client.post(lab.web+f'/api/v1/alerts/{aid}/retry?service={name}&environment=staging',
                           headers=lab.headers[name], json={'reason': '隔离演练，已确认可重试'})


def relay(lab):
    """Preserve the relay's label and send every row to a disposable Go receiver."""
    routes = json.loads((lab.home/'routes.json').read_text(encoding='utf-8'))
    for row in routes['routes']:
        if row['service']=='worker':
            row['label_environment'] = 'tokyo'
    save(lab.home/'routes.json', routes)
    lab.start_web()
    lab.start_go()
    sent = []

    def deliver(row):
        response = lab.post('worker', [row])
        check(response.status_code==202 and response.json().get('accepted')==1, 'relay did not deliver')
        sent.append(('worker',[row]))

    report = relay_replay(deliver=deliver,count=100)
    check(report.pop('delivered')==['firing']*100+['resolved']*100, 'snapshot order changed')
    check([row['sent'] for row in report['timeline']]==[100,0,0,100], 'retransmit or early recovery')
    save(lab.out/'input.json', sent)
    save(lab.out/'timeline.json', report['timeline'])
    check(lab.drain(60)=={'completed':100}, 'relay backlog')
    audit,_ = lab.audit(expected(sent))
    return dict(**audit,**report,requests=len(sent),passed=not audit['mismatch'] and audit['delivered']==100)


def recovery(lab):
    """S4/S5, including real bridge commits and a natural lease expiry."""
    trace, data = [], []

    def mark(event, **fields):
        trace.append(dict(event=event, at=time.time(), **fields))
        save(lab.out/'timeline.json', trace)

    def post(items, name='worker'):
        r = lab.post(name, items)
        check(r.status_code == 202 and r.json()['accepted'] == len(items), 'unexpected rejection')
        data.append((name, items))

    lab.start_web()
    proxy = Bridge(lab)
    proxy_env = {'OPSPILOT_BRIDGE_URL': proxy.url}
    lab.start_go(proxy_env)
    a, b = alert(1), alert(1, ns=1)
    first = alert(2, rule='RecoveryFirst')
    post([a, resolved(a), a, b, resolved(first), first])
    post([alert(1, 'checkout')], 'checkout')
    broken = lab.post('worker', [alert(3), dict(alert(4), fingerprint='bad input')])
    check(broken.status_code == 422, 'matched invalid row did not reject batch')
    check(lab.drain(15) == {'completed': 3}, 'S4 ordering')
    check(not lab.audit(expected(data))[0]['mismatch'], 'S4 orphan or unexpected delivery')
    mark('nanoseconds_recovery_first_and_bad_batch', rejected=broken.status_code)
    lost = alert(5)
    proxy.mode = 'drop'
    post([lost])
    check(lab.drain(40) == {'completed': 4}, 'failed to recover lost receipt')
    _, jid, _, tries, _ = state(lab, lost)
    check(tries >= 2 and sum(t[0] == jid for t in proxy.attempts) == tries, 'retry identity changed')
    mark('response_lost_after_python_commit', job=jid, attempts=tries)
    failed = alert(6)
    proxy.mode = 'reject'
    post([failed])
    check(lab.drain(15).get('failed') == 1, 'permanent rejection not recorded')
    aid, jid, _, _, code = state(lab, failed)
    check(code == 'BRIDGE_PAYLOAD_REJECTED', 'missing failure code')
    check(retry(lab, 'checkout', aid).status_code == 409, 'foreign retry passed')
    check(retry(lab, 'worker', aid).status_code == 202, 'manual retry not accepted')
    check(retry(lab, 'worker', aid).status_code == 409, 'duplicate retry passed')
    check(lab.drain(15) == {'completed': 5}, 'failed retry did not complete')
    with lab.database() as conn:
        audit = conn.execute("""SELECT actor,previous_error,attempt FROM opspilot_control.retry_audit
                               WHERE job_id=%s""", (jid,)).fetchall()
    check(audit == [('alice', code, 1)], 'retry audit does not match owner')
    mark('manual_retry_of_permanent_failure', job=jid, audit=audit)

    interrupted = alert(7)
    proxy.mode = 'block'
    post([interrupted])
    check(proxy.blocked.wait(12), 'did not enter bridge')
    _, original, status, attempt, _ = state(lab, interrupted)
    check(status == 'running' and attempt == 1, 'missing active lease')
    stop(lab.receiver)
    proxy.resume.set()
    lab.start_go(proxy_env)
    mark('restart_after_claim', job=original)

    db_item = alert(8)
    docker('stop', '-t', '5', lab.pg, env=clean_env())
    try:
        check(lab.client.get(lab.go+'/readyz').status_code == 503, 'receiver falsely ready')
        unavailable = lab.post('worker', [db_item])
        check(unavailable.status_code == 503, 'acknowledged without storage')
        mark('storage_offline', rejected=unavailable.status_code)
    finally:
        docker('start', lab.pg, env=clean_env())
    wait('database reconnected', lambda: lab.client.get(lab.go+'/readyz').is_success
         and lab.client.get(lab.web+'/readyz').is_success)
    post([db_item])
    check(lab.drain(90) == {'completed': 7}, 'could not drain after restart')
    _, jid, status, attempt, _ = state(lab, interrupted)
    check(original == jid and status == 'completed' and attempt == 2, 'new id after lease expiry')
    mark('reclaimed_original_id', job=jid, attempts=attempt)
    # Restart with all new features disabled, using the same two databases.
    stop(lab.receiver)
    lab.start_go({'OPSPILOT_HOTSPOT_MODE': 'off', 'OPSPILOT_DISPATCH_WORKERS': '',
                  'OPSPILOT_DISPATCH_PER_ROUTE': '', 'OPSPILOT_ALERT_BATCH_WRITE': 'false'})
    post([resolved(db_item), alert(9)])
    check(lab.drain(15) == {'completed': 8}, 'serial fallback not working')
    cold = lab.get('checkout', 'alerts?service=worker&environment=staging')
    check(cold.status_code == 404, 'cross-scope alert access')
    disabled = lab.get('worker', 'alert-hotspots?service=worker&environment=staging')
    check(disabled.status_code == 200 and disabled.json()['quality'] == 'disabled', 'off mode did not retire Redis reads')
    mark('rollback_switches', cold_access=cold.status_code)
    save(lab.out/'input.json', data)
    save(lab.out/'bridge-attempts.json', proxy.attempts)
    result, _ = lab.audit(expected(data))
    with lab.database('incident') as conn:
        runs = conn.execute("SELECT count(*) FROM research_runs").fetchone()[0]
        closed = conn.execute("SELECT count(*) FROM incidents WHERE business_status='resolved'").fetchone()[0]
    result.update(passed=not (result['mismatch'] or runs or closed) and result['skips'] == {'NOT_AUTHORIZED': 8},
                  diagnosis_runs=runs, automatically_closed=closed, checks=[r['event'] for r in trace])
    return result


def check_packaged_releases(lab, baseline):
    """Exercise the checkout launcher against both versions, including rollback."""
    # Keep the launcher and manifests away from any local .env or active site.
    root = lab.home / 'package-check'
    (root / 'scripts').mkdir(parents=True)
    launcher = root / 'scripts' / 'opspilot.py'
    shutil.copy2(ROOT / 'scripts' / 'opspilot.py', launcher)
    shutil.copy2(ROOT / 'scripts' / 'opspilot_state.py', launcher.with_name('opspilot_state.py'))
    for name, binary, source in [('1'*32, baseline, baseline.parent/'app'), ('2'*32, lab.exe, ROOT/'app')]:
        release = root / 'releases' / name
        shutil.copytree(source, release/'app', ignore=shutil.ignore_patterns('__pycache__','*.pyc','data','.env*'))
        shutil.copy2(binary, release/'control.exe')

    def preflight(name, cap):
        save(root/'release.json', {'active': name})
        env = dict(lab.env, PYTHONPATH='', OPSPILOT_HOME=str(root), OPSPILOT_SERVICE_MAX_AUTO_PENDING=str(cap))
        return sp.run([sys.executable, str(launcher), 'check'], cwd=root, env=env, timeout=30,
                      stdout=sp.PIPE, stderr=sp.STDOUT)

    check(preflight('1'*32, 0).returncode == 0, 'launcher cannot validate V1.0 package')
    check(preflight('2'*32, 2).returncode == 0, 'launcher cannot validate V1.1 queue cap')
    invalid = preflight('2'*32, 101)
    check(invalid.returncode != 0 and b'OPSPILOT_SERVICE_MAX_AUTO_PENDING must be' in invalid.stdout,
          'launcher accepted an out-of-range queue cap')
    unsupported = preflight('1'*32, 2)
    check(unsupported.returncode != 0 and b'active release does not support' in unsupported.stdout,
          'rollback silently dropped the queue cap')
    check(preflight('1'*32, 0).returncode == 0, 'rollback preflight failed after disabling the cap')


def rollback(lab, baseline):
    """Start the actual V1.0, upgrade both processes, then reopen both DBs on V1.0."""
    check_packaged_releases(lab, baseline)
    current = lab.exe
    proxy = Bridge(lab)
    data, trace = [], []

    def switch(binary):
        if lab.backend:
            stop(lab.receiver)
            lab.stop_web()
        lab.exe = binary
        lab.start_web()
        lab.start_go({'OPSPILOT_BRIDGE_URL': proxy.url})
        trace.append({'version': BASELINE if binary == baseline else 'working-tree'})

    def submit(items, service='worker'):
        r = lab.post(service, items)
        check(r.status_code == 202 and r.json()['accepted'] == len(items), 'rollback input rejected')
        data.append((service, items))

    def reject(item, count):
        proxy.mode = 'reject'
        submit([item])
        check(lab.drain(15) == {'completed': count, 'failed': 1}, 'expected a durable failed job')
        aid, jid, status, attempts, code = state(lab, item)
        check((status, attempts, code) == ('failed', 1, 'BRIDGE_PAYLOAD_REJECTED'), 'unexpected handoff')
        trace[-1].update(failed_id=jid, completed=count)
        return aid, jid

    def reclaim(item, pair, count):
        aid, jid = pair
        check(retry(lab, 'worker', aid).status_code == 202, 'new process could not retry old dispatch')
        check(lab.drain(15) == {'completed': count}, 'handoff did not complete')
        check(state(lab, item)[:4] == (aid, jid, 'completed', 2), 'changed identity during handoff')
        check(lab.get('worker', 'incidents/'+jid).status_code == 200, 'owner cannot read restored ticket')
        trace[-1]['retried_id'] = jid

    a, b, c, d = [alert(i) for i in range(4)]
    switch(baseline)
    submit([a, a])
    check(lab.drain(15) == {'completed': 1}, 'baseline did not deliver')
    first_id = state(lab, a)[1]
    before = reject(b, 1)
    switch(current)
    reclaim(b, before, 2)
    submit([a, resolved(a), b])
    submit([alert(1, 'checkout')], 'checkout')
    check(lab.drain(15) == {'completed': 3}, 'upgrade did not deliver')
    after = reject(c, 3)
    switch(baseline)
    reclaim(c, after, 4)
    submit([resolved(b), a, c, d])
    check(lab.drain(15) == {'completed': 5}, 'rollback did not deliver')
    check(state(lab, a)[1] == first_id, 'original ticket was replaced')
    check(lab.get('checkout','incidents/'+first_id).status_code == 404, 'ownership lost on rollback')
    with lab.database() as conn:
        audited = conn.execute("""SELECT actor,job_id::text FROM opspilot_control.retry_audit""").fetchall()
    check(len(audited) == 2 and set(audited) == {('alice',before[1]),('alice',after[1])},
          'retry audit did not survive rollback')
    trace[-1]['completed'] = 5
    save(lab.out/'timeline.json', trace)
    save(lab.out/'input.json', data)
    result, _ = lab.audit(expected(data))
    return dict(**result, versions=[row['version'] for row in trace], audited_retries=len(audited),
                package_preflight='passed',
                passed=not result['mismatch'] and result['skips'] == {'NOT_AUTHORIZED':5})


def admission(lab):
    """S9. Hold a lease while additional alerts compete for service slots."""
    check(lab.env['OPSPILOT_DRILL'] == 'offline', 'offline adapter required')
    gate = Bridge(lab)
    services = json.loads((lab.home/'services.json').read_text(encoding='utf-8'))
    for row in services['services']:
        row['observations']['alerts']['url'] = gate.url
    save(lab.home/'services.json', services)
    now = datetime.now(timezone.utc)

    def policy(service, owner, rule, *, expired=False):
        return dict(tenant_id='qa', owner=owner, service=service, environment='staging',
                    rule=rule, severities=['high'], cooldown_seconds=0, daily_calls=6,
                    model_budget=6, tool_budget=8,
                    expires_at=(now+timedelta(minutes=-10 if expired else 10)).isoformat())

    save(lab.home/'policies.json', [policy('worker','alice','WorkerDown'),
                                   policy('worker','alice','RecoveryFirst'),
                                   policy('checkout','bob','CheckoutErrors',expired=True),
                                   policy('checkout','bob','RecoveryFirst')])
    lab.env.update(OPSPILOT_MAX_PENDING='3', OPSPILOT_SERVICE_MAX_AUTO_PENDING='2')
    lab.start_web()
    lab.start_go()
    data = []

    def post(name, rows):
        r = lab.post(name, rows)
        check(r.status_code == 202 and r.json()['accepted'] == len(rows), 'admission input rejected')
        data.append((name, rows))

    def snapshot():
        with lab.database('incident') as conn:
            return conn.execute("""SELECT service, state, reason, reserved, count(*) FROM diagnosis_queue
                                   GROUP BY 1,2,3,4 ORDER BY 1,2,3,4""").fetchall()

    first = alert(1000)
    second = alert(1002,rule='RecoveryFirst')
    cold = alert(2001,'checkout',rule='RecoveryFirst')
    post('worker', [first]*10)
    try:
        check(gate.blocked.wait(10), 'scheduler did not check the live alert')
        # Leave the first lease in place. Go receives a real recovery before
        # Python reads the current state and releases the reservation.
        post('worker', [resolved(first), alert(1001)])
        check(lab.drain(3) == {'completed':2}, 'daily budget test did not commit')
        post('worker', [second, resolved(second)])
        check(lab.drain(3) == {'completed':3}, 'second service slot not filled')
        post('worker', [alert(i) for i in range(1003, 1007)])
        post('checkout', [alert(2000,'checkout'), cold, resolved(cold)])
        check(lab.drain(3) == {'completed':9}, 'admission fixtures not delivered')
        held = snapshot()
        save(lab.out/'admission-held.json', held)
        check(held == [
            ('checkout','skipped','AUTHORIZATION_EXPIRED',0,1),
            ('checkout','waiting',None,6,1),
            ('worker','leased',None,6,1),
            ('worker','skipped','DAILY_BUDGET',0,1),
            ('worker','skipped','SERVICE_AUTO_QUEUE_FULL',0,4),
            ('worker','waiting',None,6,1),
        ], 'service cap or reservation mismatch')
    finally:
        gate.resume.set()
    wait('release reservations', lambda: all(row[1]=='skipped' for row in snapshot()), 12)
    final = snapshot()
    check(all(row[3] == 0 for row in final), 'leaked model reservation')
    with lab.database('incident') as conn:
        counts = conn.execute("""SELECT (SELECT count(*) FROM research_runs),
            (SELECT count(*) FROM run_operations WHERE kind='model'),
            (SELECT count(*) FROM incident_repairs),
            (SELECT count(*) FROM incidents WHERE business_status='resolved')""").fetchone()
    check(counts == (0,0,0,0), 'unexpected diagnosis, repair or case closure')
    for name, count in [('worker',7),('checkout',2)]:
        jobs = lab.get(name, 'diagnosis-queue').raise_for_status().json()['items']
        check(len(jobs)==count and all(job['service']==name for job in jobs), 'queue identity mismatch')
    save(lab.out/'input.json', data)
    audit, _ = lab.audit(expected(data))
    passed = not audit['mismatch'] and audit['skips'] == {
        'SERVICE_AUTO_QUEUE_FULL':4, 'DAILY_BUDGET':1, 'AUTHORIZATION_EXPIRED':1, 'ALERT_RECOVERED':3}
    return dict(**audit, passed=passed, reserved_after=0, service_limit=2, global_limit=3,
                diagnosis_runs=counts[0], model_calls=counts[1], repairs=counts[2], closed=counts[3])


def summary(lab, name='worker'):
    return lab.get(name, 'alert-hotspots?service='+name+'&environment=staging').raise_for_status().json()


def metrics(lab, url):
    text = lab.client.get(url+'/metrics', headers=lab.bearer('worker', 'ALERT_READ')).raise_for_status().text
    return {row.split()[0]: float(row.split()[1]) for row in text.splitlines() if row.startswith('opspilot_')}


async def read_load(lab):
    """Issue 1000 shared reads plus an independent scope and unauthorized probes."""
    base = lab.go+'/internal/v1/alert-hotspots?environment=staging&source=qa-'
    start = asyncio.Event()
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=1050), trust_env=False,
                                     timeout=aiohttp.ClientTimeout(total=10)) as session:
        async def get(name, scope):
            await start.wait()
            async with session.get(base+scope+'&service='+scope,
                                   headers=lab.bearer(name, 'ALERT_READ'), allow_redirects=False) as r:
                body = await r.json()
                if scope != name:
                    check(r.status == 403, 'foreign scope succeeded')
                else:
                    check(r.status == 200 and body['service'] == name, 'wrong cache scope')
                return r.status
        jobs = [asyncio.create_task(get('worker', 'worker')) for _ in range(1000)]
        for _ in range(10):
            jobs.extend([asyncio.create_task(get('checkout', 'checkout')),
                         asyncio.create_task(get('worker', 'checkout'))])
        await asyncio.sleep(0)
        start.set()
        return dict(Counter(await asyncio.gather(*jobs)))


def redis_checks(lab):
    url = lab.env['OPSPILOT_REDIS_URL'].rsplit('/', 1)[0]+'/15'
    env = dict(clean_env(), OPSPILOT_REDIS_TEST_URL=url)
    log = lab.out/'redis-tests.log'
    with log.open('wb') as f:
        proc = sp.run(['go', '-C', 'control', 'test', '-count=1', '-v', '-run', '^TestRedis', './...'],
                      cwd=ROOT, env=env, stdout=f, stderr=sp.STDOUT, timeout=180)
    check(proc.returncode == 0, 'see redis-tests.log')
    rows = [json.loads(line.split('V11_REDIS_RESULT ', 1)[1])
            for line in log.read_text(encoding='utf-8').splitlines() if 'V11_REDIS_RESULT ' in line]
    check(len(rows) == 2 and rows[0]['commands'] > rows[1]['commands'], 'Redis comparison missing')
    return rows


def hotspots(lab):
    """S7/S8. Both receivers share one service budget, DB and disposable Redis."""
    cache = lab.cache[0]
    data, timeline = [], []
    result = dict(writes=redis_checks(lab))
    lab.start_web()
    other = f'http://127.0.0.1:{port()}'
    urls = (lab.go, other)
    settings = dict(OPSPILOT_DISPATCH_RATE='40', OPSPILOT_DISPATCH_STORM_RATE='12',
                    OPSPILOT_DISPATCH_LOCAL_RATE='4', OPSPILOT_DISPATCH_BURST='6')
    for url in urls:
        lab.start_go(settings, url)
    result['rates'] = settings

    def health():
        return [lab.client.get(u+'/readyz').raise_for_status().json()['hotspots'] for u in urls]

    def mark(label):
        item = dict(label=label, at=time.time(), health=health(), snapshot=summary(lab),
                    counters=[{k:v for k,v in metrics(lab,u).items()
                               if k.endswith('_total') or k=='opspilot_dispatch_depth'} for u in urls])
        timeline.append(item)
        save(lab.out/'timeline.json', timeline)
        return item

    def receive(rows, name='worker', url=None):
        check(lab.post(name, rows, url).status_code == 202, 'unexpected webhook rejection')
        data.append((name, rows))

    def clock():
        sec, us = docker('exec', cache, 'redis-cli', 'TIME', env=clean_env()).splitlines()
        return int(sec)+int(us)*.000001

    def grant(row, metric):
        return [x['opspilot_dispatch_'+metric+'_total'] for x in row['counters']]

    check(mark('cold')['snapshot']['state'] == 'UNKNOWN', 'startup appeared healthy')
    wait('both complete windows', lambda: health() == ['ready','ready'], 85)
    check(mark('ready')['snapshot']['quality'] == 'complete', 'not ready')
    receive([alert(0)]*1000)
    wait('complete firing bucket', lambda: summary(lab)['total']['firing'] == 1000, 12)
    snap = mark('repeat_only')['snapshot']
    check(snap['state'] == 'STORM' and snap['quota'] == 'normal' and snap['total']['new_jobs'] == 1,
          'pure repeats tightened rate or lost counts')
    check(lab.get('checkout','alert-hotspots?service=worker&environment=staging').status_code == 404,
          'foreign Python summary succeeded')
    # Separate from the sampler and the previous snapshot's one-second TTL.
    time.sleep(1.15)
    time.sleep((2-time.time()%5)%5)
    before = metrics(lab,lab.go)
    start = time.perf_counter()
    result['read_status'] = asyncio.run(read_load(lab))
    result['read_ms'] = round((time.perf_counter()-start)*1000,2)
    after = metrics(lab,lab.go)
    result['read_origins'] = int(after['opspilot_hotspot_reads_total']-before['opspilot_hotspot_reads_total'])
    check(result['read_origins'] == 2, 'expected one read per authenticated range')
    start_row = mark('before_grants')
    first = clock()
    for n in range(3):
        receive([alert(i) for i in range(1+500*n,501+500*n)],url=urls[n%2])
        time.sleep(5)
        last = mark('rising_'+str(n+1))
    elapsed = clock()-first
    check(any(r['snapshot']['quota']=='storm' for r in timeline), 'missing storm transition')
    issued = [int(end-begin) for begin,end in zip(grant(start_row,'permits'),grant(last,'permits'))]
    result.update(grants=issued, elapsed_s=elapsed, upper_bound=int(6+elapsed*40))
    check(min(issued)>0 and sum(issued)<=result['upper_bound'], 'shared global rate violated')
    check(sum(grant(last,'limited'))>0, 'limiting never executed')
    docker('stop', '-t', '3', cache, env=clean_env())
    try:
        wait('both local fallbacks', lambda: health()==['degraded','degraded'], 15)
        offline = mark('offline')
        check(offline['snapshot']['quality']=='degraded', 'stale healthy summary')
        receive([resolved(alert(50)), alert(1501)])
        receive([resolved(alert(1502)), alert(1502)])
        receive([alert(10,'checkout')], 'checkout', other)
        wait('cold delivery without Redis', lambda: (state(lab, alert(10,'checkout')) or [None]*3)[2]=='completed', 15)
    finally:
        docker('start', cache, env=clean_env())
    wait('both warming', lambda: health()==['warming','warming'], 15)
    warming = mark('recovery')
    time.sleep(3)
    after = mark('local_recovery')
    local = sum(grant(after,'local_permits'))-sum(grant(warming,'local_permits'))
    check(after['snapshot']['state']=='UNKNOWN' and 0<local<=2*(1+4*(after['at']-warming['at']+.2)),
          'unbounded fallback or premature return to normal')
    result['local_grants_3s'] = local
    wait('full recovery', lambda: health()==['ready','ready'], 85)
    check(mark('warmed')['snapshot']['quality']=='complete', 'could not rebuild statistics')
    result['states'] = lab.drain(150)
    save(lab.out/'input.json', data)
    audit,_ = lab.audit(expected(data))
    mark('drained')
    result.update(audit, passed=not audit['mismatch'] and audit['skips']=={'NOT_AUTHORIZED':1503})
    return result

"""Disposable black-box rehearsal. No production URLs, credentials or model calls by default."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess as sp
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time

import httpx
import psycopg
import yaml

if __package__:
    from .opspilot_state import read_state
else:
    from opspilot_state import read_state

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT/'scripts'
sys.path.insert(0,str(ROOT/'app'))
UTC = timezone.utc
SERVICES = [('worker','WorkerDown','alice','QA_WORKER_'), ('checkout','CheckoutErrors','bob','QA_API_')]


def wait(label, check, timeout=50):
    end = time.monotonic() + timeout
    while time.monotonic()<end:
        try:
            value = check()
            if value:
                return value
        except (httpx.TransportError,psycopg.OperationalError):
            pass
        time.sleep(.5)
    raise RuntimeError('timeout: '+label)


used_ports=set()


def port():
    # Windows allocates ephemeral client ports starting at 49152. Avoid the
    # close-to-bind race with concurrent DB tests that create many connections.
    for _ in range(100):
        value=20000+secrets.randbelow(24000)
        if value in used_ports:
            continue
        try:
            with socket.socket() as s:
                s.bind(('127.0.0.1',value))
                used_ports.add(value)
                return value
        except OSError:
            continue
    raise RuntimeError('no free rehearsal ports')


def save(path, data):
    path.write_text(json.dumps(data,indent=2,default=str,ensure_ascii=False), encoding='utf-8')


def docker(*args, **kwargs):
    return sp.check_output(['docker',*args],**kwargs).decode().strip()


class Target(BaseHTTPRequestHandler):
    failing = False

    def log_message(self,*args):
        pass

    def do_GET(self):
        if self.path=='/worker' and self.failing:
            self.send_error(503)
            return
        self.send_response(200)
        self.send_header('Content-Type','text/plain; version=0.0.4')
        self.end_headers()
        value = 'qa_worker_active 1' if self.path=='/worker' else 'qa_error_rate '+('0.45' if self.failing else '0')
        self.wfile.write((value+'\n').encode())


def configure(home, env, web, go, prom, live):
    services, routes, auth, headers = [], [], [], {}
    for name,rule,owner,prefix in SERVICES:
        for key in ('ALERT','BRIDGE','DEPLOYMENT','DEPLOYMENT_READ','ALERT_READ','RETRY'):
            env[prefix+key+'_TOKEN']=secrets.token_hex(32)
        token=secrets.token_hex(32)
        if name=='worker' and not live and env.get('QA_INSPECT_BEARER'):
            token=env['QA_INSPECT_BEARER']
        headers[name]={'Authorization':'Bearer '+token}
        auth.append(dict(tenant_id='qa',user_id=owner,role='operator',token_sha256=hashlib.sha256(token.encode()).hexdigest()))
        source='qa-'+name
        routes.append(dict(tenant_id='qa',owner=owner,service=name,environment='staging',version='v1',
                           source=source,label_service=name,label_environment='qa',rules=[rule,'RecoveryFirst'],prefix=prefix))
        metric='worker_up' if name=='worker' else 'error_rate'
        selector='up{job="worker"}' if name=='worker' else 'qa_error_rate{job="checkout"}'
        metrics={metric:dict(query='max('+selector+')',freshness_query='time()-max(timestamp('+selector+'))',
            unit='targets' if name=='worker' else 'ratio',
            description='1 means successful scrape, 0 means failed scrape. This does not prove process failure.'
                if name=='worker' else 'Observed error ratio of staging checkout.')}
        services.append(dict(tenant_id='qa',users=[owner],service=name,environment='staging',version='v1',
            observations=dict(alerts=dict(url=go,owner=owner,source=source,authorization_env=prefix+'ALERT_READ_TOKEN',
                             retry_env=prefix+'RETRY_TOKEN'),prometheus=dict(url=prom),metrics=metrics,
                             deployments=dict(url=go,authorization_env=prefix+'DEPLOYMENT_READ_TOKEN'))))
    policy=dict(tenant_id='qa',owner='alice',service='worker',environment='staging',rule='WorkerDown',severities=['high'],
        cooldown_seconds=600,daily_calls=8,model_budget=8,tool_budget=12,expires_at=(datetime.now(UTC)+timedelta(minutes=12)).isoformat())
    for name,data,key in [('services',dict(services=services),'INCIDENT_SERVICES_FILE'),
                          ('routes',dict(routes=routes),'OPSPILOT_ROUTES_FILE'),
                          ('auth',dict(principals=auth),'INCIDENT_AUTH_FILE'),
                          ('policies',[policy],'OPSPILOT_AUTOMATION_FILE')]:
        save(home/(name+'.json'),data)
        env[key]=str(home/(name+'.json'))
    env.update(OPSPILOT_HOME=str(home),OPSPILOT_PORT=web.split(':')[-1],OPSPILOT_BRIDGE_URL=web,
        OPSPILOT_CONTROL_ADDR=go.split('//')[-1],INCIDENT_CHECKPOINT_MODE='postgres_v1',
        INCIDENT_MAX_CONCURRENCY='2',OPSPILOT_DRILL='live' if live else 'offline',INCIDENT_MAX_MODEL_CALLS='8',
        INCIDENT_MAX_TOOL_CALLS='12',INCIDENT_MAX_SECONDS='240')
    if not live:
        env.update(MODEL_API_KEY='offline-only',MODEL='isolated-scripted',MODEL_BASE_URL='http://127.0.0.1:9',MODEL_EXTRA_BODY='{}')
    return headers


def monitoring(home,env,target,am_port,control_port):
    route=dict(receiver='worker', group_by=['alertname'],group_wait='1s',group_interval='2s',repeat_interval='2m',
               routes=[dict(receiver='checkout',matchers=['service="checkout"'])])
    receivers, jobs, rules = [],[],[]
    for name,rule,owner,prefix in SERVICES:
        jobs.append(dict(job_name=name,metrics_path='/'+name,static_configs=[dict(targets=[f'host.docker.internal:{target}'])]))
        rules.append(dict(alert=rule,expr='up{job="worker"} == 0' if name=='worker' else 'qa_error_rate{job="checkout"} > 0.1',
            labels=dict(service=name,environment='qa',severity='high')))
        receivers.append(dict(name=name,webhook_configs=[dict(send_resolved=True,
            url=f'http://host.docker.internal:{control_port}/api/v1/webhooks/alertmanager',
            http_config=dict(authorization=dict(type='Bearer',credentials=env[prefix+'ALERT_TOKEN'])))]))
    docs={'alertmanager': dict(route=route,receivers=receivers),
          'rules':dict(groups=[dict(name='qa',rules=rules)]),
          'prometheus':{'global':dict(scrape_interval='2s',evaluation_interval='2s',scrape_timeout='1s'),
             'rule_files':['/qa/rules.yml'],'scrape_configs':jobs,
             'alerting':dict(alertmanagers=[dict(static_configs=[dict(targets=[f'host.docker.internal:{am_port}'])])])}}
    for name,doc in docs.items():
        (home/(name+'.yml')).write_text(yaml.safe_dump(doc),encoding='utf-8')


def run(args, stack, home, report, out):
    env={k:v for k,v in os.environ.items() if not k.startswith(('OPSPILOT_','INCIDENT_','POSTGRES_','QA_'))}
    env.update(PYTHONPATH=os.pathsep.join([str(ROOT/'app'),str(ROOT)]),PYTHONUTF8='1',
               OPSPILOT_DB_CONTAINER='')
    if args.inspect and not args.live_once:
        env['QA_INSPECT_BEARER']=os.environ['QA_INSPECT_BEARER']
    def container(image,internal,*options,command=()):
        cid=docker('run','--rm','--pull','never','-d','-p',f'127.0.0.1:{port()}:{internal}',*options,image,*command,env=env)
        stack.callback(docker,'stop','-t','3',cid)
        addr=docker('port',cid,str(internal)+'/tcp').split(':')[-1]
        return cid,addr
    secret=secrets.token_hex(24)
    env['POSTGRES_PASSWORD']=secret
    image='pgvector/pgvector:0.8.7-pg16-bookworm' if args.checks else 'postgres:16-alpine'
    db,dbport=container(image,5432,'-e','POSTGRES_PASSWORD')
    del env['POSTGRES_PASSWORD']
    dsn=f'postgresql://postgres:{secret}@127.0.0.1:{dbport}/'
    with wait('postgres',lambda:psycopg.connect(dsn+'postgres',autocommit=True)) as conn:
        for name in ['control_test','incident_test','restore_test','queue_test']:
            conn.execute('CREATE DATABASE '+name)
    env.update(POSTGRES_DSN=dsn+'incident_test',OPSPILOT_CONTROL_DSN=dsn+'control_test')
    def step(command, name, settings=env):
        with (out/(name+'.log')).open('wb') as log:
            sp.run(command,cwd=ROOT,env=settings,stdout=log,stderr=sp.STDOUT,check=True)
    if args.checks or args.queue_tests:
        checkenv=dict(env,OPSPILOT_CONTROL_TEST_DSN=dsn+'control_test',INCIDENT_TEST_POSTGRES_DSN=dsn+'queue_test',
                      INCIDENT_TEST_RUNBOOK_DSN=dsn+'queue_test',DASHSCOPE_API_KEY='test-only',
                      INCIDENT_LOG_DIR=str(home/'checks-log'))
        step(['go','-C','control','test','-count=1','./...'],'go-tests',checkenv)
        extended=['tests.storage.test_v2_postgres','tests.storage.test_runbook_pgvector',
              'tests.storage.test_checkpoint_recovery','tests.storage.test_checkpoint_edges',
              'tests.storage.test_checkpoint_exceptions','tests.storage.test_followups',
              'tests.storage.test_v2_manual_repair'] if args.checks else []
        step([sys.executable,'-m','unittest','tests.api.test_control_bridge','tests.api.test_alerts','tests.api.test_operations',
              'tests.storage.test_operations','tests.tools.test_v1_observations',*extended,'-v'],'python-tests',checkenv)
        report['database_tests']='passed'
    step(['go','-C','control','build','-o',str(home/'control.exe'),'.'],'build')
    target=ThreadingHTTPServer(('127.0.0.1',0),Target)
    Thread(target=target.serve_forever,daemon=True).start()
    stack.callback(target.server_close)
    stack.callback(target.shutdown)
    stack.callback(setattr,Target,'failing',False)
    with httpx.Client(trust_env=False,timeout=6) as client:
        web_port,go_port=port(),port()
        web,go=f'http://127.0.0.1:{web_port}',f'http://127.0.0.1:{go_port}'
        monitor=home/'monitor'
        monitor.mkdir()
        # Containers mount only their own configuration and ephemeral webhook credentials.
        headers=configure(home,env,web,go,'http://127.0.0.1:1',args.live_once)
        am_port=port()
        monitoring(monitor,env,target.server_port,am_port,go_port)
        am=docker('run','--rm','--pull','never','-d','-p',f'127.0.0.1:{am_port}:9093','-v',
            str(monitor/'alertmanager.yml')+':/qa/alertmanager.yml:ro','prom/alertmanager:v0.34.1',
            '--config.file=/qa/alertmanager.yml','--cluster.listen-address=')
        stack.callback(docker,'stop','-t','2',am)
        prom_id,prom_port=container('prom/prometheus:v3.14.0',9090,'-v',str(monitor/'rules.yml')+':/qa/rules.yml:ro',
            '-v',str(monitor/'prometheus.yml')+':/qa/prometheus.yml:ro',command=['--config.file=/qa/prometheus.yml'])
        prom='http://127.0.0.1:'+prom_port
        services=json.loads((home/'services.json').read_text())
        for b in services['services']:
            b['observations']['prometheus']['url']=prom
        save(home/'services.json',services)
        def sample(query):
            data=client.get(prom+'/api/v1/query',params={'query':query})
            return data.json()['data']['result'] if data.is_success else []
        def healthy():
            values=sample('up')
            return len(values)==2 and all(v['value'][1]=='1' for v in values) and client.get(prom+'/api/v1/alertmanagers').json()['data']['activeAlertmanagers']
        wait('both baseline scrapes and Alertmanager',healthy)
        report['baseline']=sample('up')
        print('Baseline healthy',flush=True)
        launcher=[sys.executable,str(SCRIPTS/'opspilot.py')]
        step(launcher+['package'],'package')
        initial=json.loads((home/'release.json').read_text())['active']
        if not args.live_once:
            step(launcher+['package'],'package-2')
            assert json.loads((home/'release.json').read_text())['active']!=initial
            step(launcher+['rollback'],'rollback')
            assert json.loads((home/'release.json').read_text())['active']==initial
            report['rollback']='previous package selected (same source build)'
        step(launcher+['check'],'check')
        log=stack.enter_context((out/'supervisor.log').open('wb'))
        proc=sp.Popen(launcher+['up'],cwd=ROOT,env=env,stdout=log,stderr=sp.STDOUT)
        def teardown():
            (home/'stop').touch()
            proc.wait(timeout=40)
        stack.callback(teardown)
        def status():
            if proc.poll() is not None:
                raise RuntimeError('supervisor exited')
            try:
                return read_state(home/'status.json')
            except FileNotFoundError:
                return {}
        wait('workbench readiness',lambda:status().get('status')=='ready')
        report['build']=status()['versions']
        step(launcher+['up'],'second-start')
        def api(name,path,method='GET',**opts):
            r=client.request(method,web+'/api/v1/'+path,headers=headers[name],**opts)
            if not r.is_success:
                raise RuntimeError(f'{path} returned {r.status_code}: '+r.text[:200])
            return r.json()
        def alerts(name):
            return api(name,'alerts?service='+name+'&environment=staging')['items']
        def tickets(name):
            return api(name,'incidents')['items']
        def queue(name):
            return api(name,'diagnosis-queue')['items']
        def post(name,rows):
            token=env[next(r[3] for r in SERVICES if r[0]==name)+'ALERT_TOKEN']
            return client.post(go+'/api/v1/webhooks/alertmanager',headers={'Authorization':'Bearer '+token},json={'alerts':rows}).raise_for_status().json()
        assert not tickets('worker') and not tickets('checkout')
        assert 'items' in api('worker','incident-demo-cases')
        probes=api('worker','services/probe?service=worker&environment=staging','POST')
        assert probes.get('alerts') and probes.get('prometheus')
        report['probes']=probes
        assert client.get(web+'/api/v1/alerts?service=checkout&environment=staging',headers=headers['worker']).status_code==404
        now=datetime.now(UTC)
        for name,_,_,_ in SERVICES:
            record=dict(labels=dict(service=name,environment='qa',alertname='RecoveryFirst'),fingerprint='same',
                   startsAt=(now-timedelta(minutes=1)).isoformat(),endsAt=now.isoformat(),status='resolved')
            post(name,[record])
            post(name,[dict(record,status='firing')])
            assert len(alerts(name))==1 and not tickets(name)
        assert alerts('worker')[0]['id']!=alerts('checkout')[0]['id']
        report['resolution_first_and_scope']='passed'
        print('Ready, triggering two isolated monitor rules',flush=True)
        Target.failing=True
        wait('two deliveries',lambda:all(len(tickets(name))==1 for name,*_ in SERVICES))
        report['firing']=sample('ALERTS{alertstate="firing"}')
        report['fault_samples'] = {'worker': sample('up{job="worker"}'),
                                   'checkout': sample('qa_error_rate{job="checkout"}')}
        assert float(report['fault_samples']['worker'][0]['value'][1]) == 0
        assert float(report['fault_samples']['checkout'][0]['value'][1]) == 0.45
        for name,rule,owner,prefix in SERVICES:
            item=next(x for x in alerts(name) if x['name']==rule)
            ticket=tickets(name)[0]
            assert ticket['service']==name and ticket['user_id']==owner and ticket['id']==item['incident_id']
            report[name]=dict(alert=item,ticket=ticket['id'],created_at=ticket['created_at'],
                delivery_ms=round((datetime.fromisoformat(ticket['created_at'])-datetime.fromisoformat(item['received_at'])).total_seconds()*1000))
            assert client.get(web+'/api/v1/incidents/'+ticket['id'],headers=headers['checkout' if name=='worker' else 'worker']).status_code==404
            if not args.live_once:
                with psycopg.connect(dsn+'control_test') as c:
                    ns=c.execute('SELECT starts_at_ns FROM opspilot_control.alerts WHERE id=%s',(item['id'],)).fetchone()[0]
                stamp=datetime.fromisoformat(item['starts_at']).strftime('%Y-%m-%dT%H:%M:%S.%f')+f'{ns:03}Z'
                post(name,[dict(labels=dict(service=name,environment='qa',alertname=rule,severity='high'),fingerprint=item['fingerprint'],
                                startsAt=stamp,status='firing')])
        skipped = queue('checkout')[0]
        assert skipped['state']=='skipped' and skipped['reason']=='NOT_AUTHORIZED' and not skipped['run_id']
        report['checkout_automatic'] = skipped['reason']
        save(out/'summary.json',report)
        def terminal():
            jobs=queue('worker')
            if jobs and jobs[0]['state'] not in ('waiting','leased','running'):
                return jobs[0]
        job=wait('automatic diagnosis',terminal,300)
        report['diagnosis']=job
        print('Diagnosis:',job['state'],job.get('reason'),flush=True)
        if job['run_id']:
            with psycopg.connect(dsn+'incident_test') as conn:
                report['queue_wait_ms'] = conn.execute("""
                    SELECT round(extract(epoch FROM (r.created_at-q.created_at))*1000)::bigint
                    FROM diagnosis_queue q JOIN research_runs r ON r.run_id=q.run_id
                    WHERE q.id=%s""", (job['id'],)).fetchone()[0]
            result=api('worker','runs/'+job['run_id'])['result']
            save(out/'report.json',result)
            report['usage']=result['run_summary']
            evidence=result.get('evidence',[])
            report['evidence_count']=len(evidence)
            report['review']=result.get('review_status')
            report['cited_evidence']=result.get('used_evidence_ids',[])
            report['reference_integrity']=bool(report['cited_evidence']) and set(report['cited_evidence']) <= {
                e['evidence_id'] for e in evidence}
            report['first_evidence_ms']=min((round((datetime.fromisoformat(e['retrieved_at'])-
                datetime.fromisoformat(report['worker']['alert']['received_at'])).total_seconds()*1000)
                for e in evidence if e.get('retrieved_at')),default=None)
        Target.failing=False
        wait('both resolved',lambda:all(all(a['status']=='resolved' for a in alerts(n)) for n,*_ in SERVICES))
        report['recovered']=sample('up')
        report['duplicate_tickets']=sum(len(tickets(n))-1 for n,*_ in SERVICES)
        assert report['duplicate_tickets']==0
        assert len(queue('worker'))==1
        metric_lines = client.get(web+'/metrics',headers=headers['worker']).raise_for_status().text.splitlines()
        report['queue_metrics'] = [line for line in metric_lines if line.startswith(
            ('opspilot_queue_', 'opspilot_budget_rejections_total '))]
        save(out/'summary.json',report)
        if not args.live_once:
            print('Checking backup/restore and database reconnect',flush=True)
            docker('exec',db,'pg_dump','-U','postgres','-d','incident_test','-f','/tmp/qa.sql')
            docker('exec',db,'psql','-U','postgres','-d','restore_test','-v','ON_ERROR_STOP=1','-f','/tmp/qa.sql')
            docker('exec',db,'pg_dump','-U','postgres','-d','control_test','-n','opspilot_control','-f','/tmp/control.sql')
            docker('exec',db,'psql','-U','postgres','-d','restore_test','-v','ON_ERROR_STOP=1','-f','/tmp/control.sql')
            with psycopg.connect(dsn+'restore_test') as conn:
                assert conn.execute('SELECT count(*) FROM incidents').fetchone()[0]==2
                assert conn.execute('SELECT count(*) FROM diagnosis_queue').fetchone()[0]==2
                linked = conn.execute("""SELECT count(*) FROM opspilot_control.incident_jobs j
                    JOIN incidents i ON i.id=j.id::text WHERE j.state='completed'""").fetchone()[0]
                assert linked == 2
                report['restored_ticket_links'] = linked
            docker('restart','-t','2',db)
            assert docker('port',db,'5432/tcp').endswith(':'+dbport)
            wait('DB reconnect',lambda:client.get(web+'/readyz').is_success and client.get(go+'/readyz').is_success)
            report['restore']='verified'
            print('Checking interrupted dispatch and receiver restart',flush=True)
            # A disabled target cannot receive the next delivery. Retry must retain the job ID.
            def interrupted(name):
                (home/('interrupt-'+name)).touch()
                wait(name+' suspended',lambda:name in status().get('unavailable',[]))
            def resume(name):
                (home/('interrupt-'+name)).unlink()
                wait(name+' restarted',lambda:name not in status().get('unavailable',[]))
            interrupted('control')
            assert len(tickets('checkout'))==1
            resume('control')
            interrupted('web')
            post('checkout',[dict(labels=dict(service='checkout',environment='qa',alertname='RecoveryFirst'),
                status='firing',fingerprint='outage',startsAt=datetime.now(UTC).isoformat())])
            with psycopg.connect(dsn+'control_test',autocommit=True) as pg:
                retry=wait('retained failed dispatch',lambda:pg.execute("""SELECT j.id::text FROM opspilot_control.incident_jobs j
                    JOIN opspilot_control.alerts a ON a.id=j.alert_id WHERE a.fingerprint='outage' AND j.state='pending'
                    AND j.attempt>0""").fetchone())
            interrupted('control')
            resume('web')
            assert len(tickets('worker'))==1 and len(tickets('checkout'))==1
            assert api('worker','runs/'+job['run_id'])['result']['run_id']==job['run_id']
            resume('control')
            wait('same deferred receipt',lambda:any(t['id']==retry[0] for t in tickets('checkout')))
            assert len(tickets('checkout'))==2
            report['retained_dispatch_id']=retry[0]
            report['restarts']=status()['restarts']
            post('checkout',[dict(labels=dict(service='checkout',environment='qa',alertname='RecoveryFirst'),
                 status='resolved',fingerprint='outage',startsAt=next(a['starts_at'] for a in alerts('checkout')
                 if a['fingerprint']=='outage'),endsAt=datetime.now(UTC).isoformat())])
            # This isolated server uses ScriptedModel. Never submit a second diagnosis to the live model.
            assert env['OPSPILOT_DRILL'] == 'offline' and api('checkout', 'incident-services')['queue_enabled']
            path = 'incidents/' + report['checkout']['ticket'] + '/queue'
            payload = dict(request_key='offline-manual', execution_mode='live', model_budget=8, tool_budget=12)
            submitted = api('checkout', path, 'POST', json=payload)
            assert api('checkout', path, 'POST', json=payload)['id'] == submitted['id']
            def manual_result():
                matches = [j for j in queue('checkout') if j['id'] == submitted['id']]
                return matches[0] if matches and matches[0]['state'] not in ('waiting','leased','running') else None
            manual = wait('manual queue delivery', manual_result, 90)
            assert manual['run_id'] and manual['state'] in ('completed','partial'), manual['reason']
            assert len([j for j in queue('checkout') if j['run_id']]) == 1
            report['checkout_manual_offline'] = {k: manual[k] for k in ('id','run_id','state','attempts')}
        assert job['state'] in ('completed','partial') and report['evidence_count']>0, 'no diagnostic evidence'
        assert 0 < report['usage']['tool_calls'] <= 12 and 0 < report['usage']['model_calls'] <= 8
        assert report['reference_integrity'], 'report lacks verifiable evidence references'
        report['outcome']='passed'
        if args.inspect and not args.live_once:
            print('Isolated workbench:',web,'until',args.inspect,'seconds or',home/'finish',flush=True)
            for _ in range(args.inspect):
                if (home/'finish').exists():
                    break
                time.sleep(1)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--live-once',action='store_true',help='one paid diagnosis with 8 model and 12 tool calls maximum')
    parser.add_argument('--checks',action='store_true')
    parser.add_argument('--queue-tests',action='store_true',help='run just the focused database and queue suites before rehearsal')
    parser.add_argument('--inspect',type=int,default=0,help='keep the offline workbench open for N seconds with QA_INSPECT_BEARER')
    args=parser.parse_args()
    if args.inspect and (args.live_once or not 1<=args.inspect<=900 or len(os.getenv('QA_INSPECT_BEARER',''))<32):
        parser.error('inspect requires offline mode, 1–900 seconds and a disposable QA_INSPECT_BEARER of at least 32 characters')
    if not (ROOT/'front/agent_front/dist/index.html').exists():
        raise SystemExit('Build the workbench first')
    if not __debug__:
        raise SystemExit('Assertions required')
    (ROOT/'tmp').mkdir(exist_ok=True)
    out=ROOT/'output'/('opspilot-v1-'+datetime.now().strftime('%Y%m%d-%H%M%S'))
    out.mkdir(parents=True)
    print(out,flush=True)
    report={'mode':'live' if args.live_once else 'offline','outcome':'blocked'}
    try:
        with TemporaryDirectory(dir=ROOT/'tmp',prefix='qa-v1-') as folder:
            home=Path(folder)
            try:
                with ExitStack() as stack:
                    run(args,stack,home,report,out)
            finally:
                for key in ('web','control'):
                    file=home/(key+'.log')
                    if file.exists():
                        # Retain only diagnostic event types. No connection strings or bearer credentials.
                        lines=[s[:200] for s in file.read_text(errors='replace').splitlines()
                               if s.startswith(('INFO:','ERROR:','RuntimeError:','ValueError:','AssertionError:'))]
                        (out/(key+'.log')).write_text('\n'.join(lines[-20:]),encoding='utf-8')
    finally:
        save(out/'summary.json',report)
    print(report['outcome'],flush=True)


if __name__=='__main__':
    main()

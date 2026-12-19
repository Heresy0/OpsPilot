"""Import the shipped dashboard into a throwaway Grafana and evaluate every panel."""
import json
import math
import secrets
import time
from urllib.parse import urlsplit

import yaml

from scripts.rehearse_v1 import ROOT, save, wait
from scripts.v11_checks import check
from scripts.v11_lab import clean_env, start_container
from scripts.v11_replay import alert, expected


PROMETHEUS = 'prom/prometheus:v3.14.0'
GRAFANA = 'grafana/grafana:13.2.3'


def dashboard(lab):
    lab.start_web()
    lab.start_go()
    jobs = []
    for name, url, headers in [('go', lab.go, lab.bearer('worker','ALERT_READ')),
                               ('python', lab.web, lab.headers['worker'])]:
        check(lab.client.get(url+'/metrics').status_code in (401, 403), 'unprotected metrics')
        jobs.append(dict(job_name=name,
                         authorization=dict(credentials=headers['Authorization'].split()[1]),
                         static_configs=[dict(targets=['host.docker.internal:'+str(urlsplit(url).port)])]))
    config = lab.home/'scrapes.yml'
    config.write_text(yaml.safe_dump({'global':{'scrape_interval':'1s','scrape_timeout':'900ms'},
                                      'scrape_configs':jobs}), encoding='utf-8')
    _, pport = start_container(lab.stack, PROMETHEUS, 9090, clean_env(),
                                '-v', str(config)+':/qa/scrapes.yml:ro',
                                command=('--config.file=/qa/scrapes.yml',))
    prom = f'http://127.0.0.1:{pport}'
    password = secrets.token_hex(24)
    _, gport = start_container(lab.stack, GRAFANA, 3000, dict(clean_env(),GF_SECURITY_ADMIN_PASSWORD=password),
                                '-e','GF_SECURITY_ADMIN_PASSWORD','-e','GF_ANALYTICS_REPORTING_ENABLED=false',
                                '-e','GF_ANALYTICS_CHECK_FOR_UPDATES=false','-e','GF_PLUGINS_PREINSTALL_DISABLED=true',
                                '-e','GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES=false')
    grafana = f'http://127.0.0.1:{gport}/api'
    auth = ('admin', password)

    def query(expr):
        response = lab.client.get(prom+'/api/v1/query', params={'query':expr})
        return response.json()['data']['result'] if response.is_success else []

    wait('both authenticated scrapes', lambda: [x['value'][1] for x in query('up')] == ['1','1'])
    wait('Grafana startup', lambda: lab.client.get(grafana+'/health').is_success)
    uid = 'qa-prometheus'
    lab.client.post(grafana+'/datasources', auth=auth, json=dict(
        uid=uid, name=uid, type='prometheus', access='proxy', url=f'http://host.docker.internal:{pport}',
        jsonData={'timeInterval':'1s'})).raise_for_status()
    health = lab.client.get(grafana+'/datasources/uid/'+uid+'/health',auth=auth).raise_for_status()
    check(health.json()['status']=='OK', 'Grafana could not reach Prometheus')
    doc = json.loads((ROOT/'monitoring/opspilot-v11.json').read_text(encoding='utf-8'))
    lab.client.post(grafana+'/dashboards/import',auth=auth, json=dict(
        dashboard=doc, overwrite=False, inputs=[dict(name='DS_PROMETHEUS', type='datasource',
                                                     pluginId='prometheus', value=uid)])).raise_for_status()
    panels = lab.client.get(grafana+'/dashboards/uid/'+doc['uid'], auth=auth).raise_for_status().json()['dashboard']['panels']
    check(len(panels)==len(doc['panels']) and all(p['datasource']['uid']==uid for p in panels),
          'dashboard or binding missing')
    data = [('worker',[alert(i)]*5) for i in range(10)]
    for name, rows in data:
        lab.post(name, rows).raise_for_status()
        time.sleep(.2)
    check(lab.drain(15)=={'completed':10}, 'dashboard workload did not complete')
    wait('all deliveries scraped',
         lambda: any(row['value'][1]=='10' for row in query('opspilot_dispatch_completed_total')))
    samples = {}
    for p in panels:
        for target in p['targets']:
            series = query(target['expr'])
            check(len(series)==1 and math.isfinite(float(series[0]['value'][1])),
                  'missing or nonfinite series on panel '+str(p['id'])+' '+target['refId'])
            samples[str(p['id'])+target['refId']] = series[0]['value'][1]
    save(lab.out/'series.json', samples)
    save(lab.out/'input.json', data)
    audit,_ = lab.audit(expected(data))
    return dict(**audit, passed=not audit['mismatch'], panels=len(panels), queries=len(samples),
                prometheus=PROMETHEUS, grafana=GRAFANA, targets=['go','python'])

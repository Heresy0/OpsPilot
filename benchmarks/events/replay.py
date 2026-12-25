"""隔离场景的投递、时间线和验收结果。生成器只在进程内保存预期标签。"""
import json
import time

from scripts.rehearse_v1 import save
from benchmarks.alerts.checks import check
from benchmarks.alerts.replay import alert, occurrence
from .audit import artifacts, audit, truth
from .lab import stamp

SCOPE = '?service=worker&environment=staging'


def signal(index, rule=None, *, severity='medium', ns=0, service='worker'):
    item = alert(index, service, rule=rule, ns=ns)
    item['labels']['severity'] = severity
    return item


def recover(item):
    return dict(item, status='resolved', endsAt='2026-01-01T00:53:00.000000013Z')


def load(path):
    return json.loads(path.read_bytes())


def write(lab, path, body, *allowed, actor='worker'):
    response = lab.client.post(lab.web+'/api/v1/'+path, json=body, headers=lab.headers[actor])
    check(response.status_code in allowed, f'{path} returned HTTP {response.status_code}')
    return response.json()


def submit(lab, items, name='worker', url=None):
    response = lab.post(name, items, url)
    check(response.status_code == 202, f'webhook returned HTTP {response.status_code}')
    data = response.json()
    check(data['accepted'] == len(items) and data['ignored'] == data['truncated'] == 0,
          'webhook returned a partial acknowledgement')


class Replay:
    def __init__(self, lab):
        self.lab = lab
        self.data, self.timeline = [], []
        self.labels = {}

    def mark(self, action, **info):
        self.timeline.append(dict(at=stamp(), action=action, **info))
        save(self.lab.out/'timeline.json', self.timeline)

    def label(self, items, group, reason=None, name='worker'):
        for item in items:
            self.labels[occurrence(name, item)] = group, reason

    def send(self, items, name='worker', url=None):
        submit(self.lab, items, name, url)
        self.data.append((name, items))

    def read(self, path, name='worker'):
        return self.lab.get(name, path).raise_for_status().json()

    def event(self, eid=None):
        if not eid:
            return self.read('events'+SCOPE)['items'][0]
        return self.read('events/'+eid+SCOPE)

    def action(self, event, kind, key, *, misgrouped=False):
        path = 'events/'+event['event_id']+'/'+kind+SCOPE
        payload = dict(expected_revision=event['revision'], request_key=key, reason='隔离演练，值班员已核查')
        if misgrouped:
            payload.update(misgrouped=True)
        reply = write(self.lab, path, payload, 200, 202)
        again = write(self.lab, path, payload, 200)
        check(again['replayed'] and again.get('job_id') == reply.get('job_id'), 'action was not idempotent')
        write(self.lab, path, dict(payload, reason='相同请求键改写原因'), 409)
        self.mark(kind, event=event['event_id'], job=reply.get('job_id'), misgrouped=misgrouped)
        return reply

    def finish(self, *, legacy=False, allow_runs=False, wanted=None, timeout=90):
        if wanted is None:
            wanted = truth(self.data, self.labels)
        hashes = artifacts(self.lab.out, self.data, wanted)
        start = time.monotonic()
        self.lab.drain(timeout)
        drain = round(time.monotonic()-start, 3)
        report, timings = audit(self.lab, wanted, legacy=legacy, allow_runs=allow_runs)
        save(self.lab.out/'latency.json', dict(columns=['job', 'service', 'first_received', 'decided',
             'committed', 'updated', 'attempt', 'reason', 'members'], rows=timings))
        statuses = [item['status'] for _, items in self.data for item in items]
        result = dict(**hashes, **report, requests=len(self.data), firing=statuses.count('firing'),
                      recoveries=statuses.count('resolved'), drain_s=drain,
                      outcome='failed' if report['differences'] else 'passed')
        save(self.lab.out/'summary.json', result)
        self.mark('reconciled', confirmed=report['confirmed'], differences=report['differences'])
        check(not report['differences'], f"两库对账失败 {self.lab.out.name} {report['differences']}")
        return result

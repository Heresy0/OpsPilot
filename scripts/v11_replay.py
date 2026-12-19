"""Deterministic alert traffic and an oracle independent of queue/front-end pagination."""
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import time

from scripts import sopilot_relay


OWNERS = {'worker': 'alice', 'checkout': 'bob'}
RULES = {'worker': 'WorkerDown', 'checkout': 'CheckoutErrors'}


def alert(index, service='worker', *, ns=0, rule=None):
    return dict(status='firing', fingerprint=f'{index:016x}',
                startsAt=f'2026-01-01T00:00:00.{ns:09d}Z',
                labels=dict(alertname=rule or RULES[service], service=service,
                            environment='qa', severity='high'))


def batches(kind, events, batch, seed):
    """Keep cold traffic at the same rate in fair and cold-only comparisons."""
    rng = random.Random(seed)
    if kind in ('fair', 'cold'):
        if batch != 1 or events % 10:
            raise ValueError('fair workloads need singletons and a multiple of ten')
        return [(name, [alert(i, name)]) for i in range(events)
                if (name := 'checkout' if i % 10 == 0 else 'worker') == 'checkout' or kind == 'fair']
    distinct = {'repeat': 1, 'mixed': max(1, events // 10), 'unique': events}[kind]
    indexes = [i % distinct for i in range(events)]
    rng.shuffle(indexes)
    return [('worker', [alert(i) for i in indexes[pos:pos + batch]])
            for pos in range(0, events, batch)]


def occurrence(name, item):
    return 'qa-' + name, name, 'staging', item['fingerprint'], *instant(item['startsAt'])


def instant(timestamp):
    second, _, fraction = timestamp.removesuffix('Z').partition('.')
    return second, int(fraction.ljust(9, '0'))


def expected(data):
    wanted = {}
    for name, rows in data:
        for item in rows:
            key = occurrence(name, item)
            if key not in wanted:
                wanted[key] = item['status'], item['status'] == 'firing'
            elif item['status'] == 'resolved':
                wanted[key] = 'resolved', wanted[key][1]
    return wanted


def reconcile(wanted, actual, tickets):
    """Return counts and a bounded sample. One missing + one extra must still fail."""
    counts, samples = Counter(), []
    def mismatch(reason, key):
        counts[reason] += 1
        if len(samples) < 10:
            samples.append((reason, key))

    seen, jobs = set(), set()
    for key, status, job, state in actual:
        if key in seen:
            mismatch('duplicate_alert', key)
        seen.add(key)
        if wanted.get(key) != (status, job is not None):
            mismatch('unexpected_status_or_job', key)
        if job is None:
            continue
        if job in jobs or state != 'completed':
            mismatch('duplicate_or_incomplete_job', job)
        jobs.add(job)
        _, service, env, fingerprint, second, ns = key
        if tickets.get(job) != ('qa', OWNERS.get(service), service, env, fingerprint, second, ns):
            mismatch('missing_or_mismatched_incident', job)
    for key in wanted.keys() - seen:
        mismatch('missing_alert', key)
    for job in tickets.keys() - jobs:
        mismatch('unexpected_incident', job)
    return {'counts': dict(counts), 'samples': samples} if counts else {}


def relay_replay(deliver=None, count=1):
    """Replay four synthetic snapshots. Never start SSH or contact Tokyo."""
    now = int(datetime(2026,1,1,0,0,30,tzinfo=timezone.utc).timestamp())
    raw = [dict(alert(i), labels={'alertname':'WorkerDown', 'environment':'tokyo', 'severity':'high'},
                status={'state':'active'}) for i in range(count)]
    route = {'rules': ['WorkerDown'], 'label_service': 'worker'}
    sent, trace = [], []

    def forward(row):
        if deliver:
            deliver(row)
        sent.append(row['status'])

    start = time.perf_counter()
    with TemporaryDirectory() as tmp:
        for i, snapshot in enumerate((raw, raw, [], [])):
            offset = 15*i
            rule = dict(state='firing' if snapshot else 'inactive', health='ok',
                        lastEvaluation=datetime.fromtimestamp(now+offset, timezone.utc).isoformat())
            before, t0 = len(sent), time.perf_counter()
            result = sopilot_relay.sync(Path(tmp)/'pending.json', snapshot, {'WorkerDown': rule},
                                        route, forward, now+offset)
            trace.append(dict(**result, offset_s=offset, sent=len(sent)-before,
                              processing_ms=round((time.perf_counter()-t0)*1000,3)))
    return dict(delivered=sent, rounds=4, timeline=trace,
                processing_ms=round((time.perf_counter()-start)*1000,3))

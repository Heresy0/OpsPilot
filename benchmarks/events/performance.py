"""三组同输入、同机、串行。测试端的单调时钟与数据库时间分开记录。"""
import asyncio
from contextlib import contextmanager
import json
from statistics import median
from threading import Event, Thread
import time

import httpx

from scripts.rehearse_v1 import save
from benchmarks.load import distribution, send
from benchmarks.alerts.checks import check
from benchmarks.alerts.replay import batches, occurrence
from .audit import artifacts, audit, reduction, truth
from .lab import COHORTS, stamp

PROFILES = {
    'burst20': ('unique', 10000, 20, 1000),
    'burst1': ('unique', 10000, 1, 1000),
    'steady': ('unique', 30000, 20, 100),
    'cold': ('cold', 3000, 1, 20),
    'fair': ('fair', 3000, 1, 200),
}


def corpus(profile, seed):
    kind, size, batch, rate = PROFILES[profile]
    data = batches(kind, size, batch, seed)
    groups = {}
    for service, items in data:
        for item in items:
            if profile == 'steady':
                # The worker route is enabled, but this registered rule is independent.
                item['labels']['alertname'] = 'RecoveryFirst'
            elif service == 'worker':
                item['labels']['severity'] = 'medium'
                groups[occurrence(service, item)] = ('hot-group', 'threshold')
    return data, groups, rate


@contextmanager
def backlog(lab):
    """Bounded sampling runs on its own connection, outside the sender's event loop."""
    done, samples, errors = Event(), [], []
    with lab.database() as db:
        def sample():
            while not done.is_set():
                try:
                    depth, pending, leased = db.execute("""SELECT count(*), count(*) FILTER(WHERE state='pending'),
                        count(*) FILTER(WHERE state='running') FROM opspilot_control.incident_jobs
                        WHERE state IN ('pending','running')""").fetchone()
                    locks, longest = db.execute("""SELECT count(*),
                        coalesce(max(extract(epoch FROM clock_timestamp()-query_start)*1000),0)::float8
                        FROM pg_stat_activity WHERE datname=current_database() AND wait_event_type='Lock'""").fetchone()
                    samples.append((time.perf_counter(), depth, pending, leased, locks, longest))
                except Exception as exc:
                    errors.append(type(exc).__name__)
                    return
                done.wait(.2)
        thread = Thread(target=sample, daemon=True)
        thread.start()
        try:
            yield samples
        finally:
            done.set()
            thread.join()
            save(lab.out/'backlog.json', samples)
            check(samples and not errors, 'backlog sampler failed')


def delivery_timings(lab, timings, first, observed, last):
    early, by_service, rows, missing = 0, {}, [], []
    # Decisions are stored on the control server. End-to-end timings use
    # the generator clock and a post-commit NOTIFY, never HTTP acceptance.
    for jid, service, arrival, decision, commit, completed, attempt, reason, keys in timings:
        sent = min((first[key] for key in keys if key in first), default=None)
        if sent is None or jid not in observed or commit is None:
            missing.append(jid)
            continue
        early += int(service == 'checkout' and observed[jid] < last)
        raw = (observed[jid]-sent)*1000
        by_service.setdefault(service, []).append(raw)
        rows.append((jid, service, sent, observed[jid], raw, (decision-arrival)*1000,
                     (commit-decision)*1000, (commit-arrival)*1000, attempt, reason))
    save(lab.out/'latency.json', dict(columns=['job', 'service', 'sent', 'observed', 'send_to_commit_ms',
        'arrival_to_decision_ms', 'decision_to_commit_ms', 'arrival_to_commit_ms', 'attempts', 'reason'],
        rows=rows, missing=missing))
    return dict(timing_complete=not missing and len(timings) == len(observed),
                commit_ms={service: distribution(values) for service, values in by_service.items()},
                cold_delivered_before_stop=early, database_clock_reversals=sum(r[5] < 0 or r[6] < 0 for r in rows),
                arrival_to_decision_ms=distribution(r[5] for r in rows),
                decision_to_commit_ms=distribution(r[6] for r in rows),
                arrival_to_commit_ms=distribution(r[7] for r in rows),
                slowest=max(rows, key=lambda r: r[4], default=None))


def stage_timings(lab, data, timings):
    """Post-drain only. Never subtract the sender clock from a database clock."""
    # This matrix sends distinct firings. The dispatch anchor was inserted
    # with its job, so its xmin dates the control commit, while the completed
    # job's xmin dates the receipt. Do not apply this to lifecycle replays.
    with lab.database() as db:
        stamps = db.execute("""SELECT j.id::text,
            extract(epoch FROM pg_xact_commit_timestamp(a.xmin))::float8,
            extract(epoch FROM pg_xact_commit_timestamp(j.xmin))::float8
            FROM opspilot_control.incident_jobs j JOIN opspilot_control.alerts a ON a.id=j.alert_id
            WHERE j.state='completed'""").fetchall()
    commits = {jid: (accepted, receipt) for jid, accepted, receipt in stamps}
    requests = json.loads((lab.out/'requests.json').read_bytes())
    edges = []
    by_service = {}
    for i, sent, lag, elapsed, status, _ in requests:
        service = data[i][0]
        edges.extend(((sent, 1), (sent+elapsed/1000, -1)))
        group = by_service.setdefault(service, dict(client_lag=[], receiver=[]))
        group['client_lag'].append(lag)
        if status == '202':
            group['receiver'].append(elapsed)
    busy = peak = 0
    for _, change in sorted(edges):
        busy += change
        peak = max(peak, busy)
    samples, missing = [], []
    for jid, service, _, decision, incident, _, *_ in timings:
        accepted, receipt = commits.get(jid, (None, None))
        if accepted is None or incident is None or receipt is None:
            missing.append(jid)
            continue
        samples.append((jid, service, decision, accepted, incident, receipt))
        group = by_service.setdefault(service, {})
        for name, start, end in (('decision_to_control', decision, accepted),
                                 ('control_to_incident', accepted, incident),
                                 ('incident_to_receipt', incident, receipt)):
            group.setdefault(name, []).append((end-start)*1000)
    save(lab.out/'stages.json', dict(columns=['job', 'service', 'decision_s', 'control_commit_s',
         'incident_commit_s', 'receipt_commit_s'], rows=samples, missing=missing))
    return dict(peak_in_flight=peak, missing_stage_times=len(missing),
                stages_ms={svc: {k: distribution(values) for k, values in group.items()}
                           for svc, group in by_service.items()})


def trial(lab, profile, cohort, seed):
    data, labels, rate = corpus(profile, seed)
    wanted = truth(data, labels if cohort == 'active' else {})
    hashes = artifacts(lab.out, data, wanted)
    lab.start_web()
    observed = lab.watch_commits()
    lab.start_go()
    for _ in range(3):
        lab.post('worker', []).raise_for_status()
    with backlog(lab) as samples:
        measured, failed, first, last = asyncio.run(send(lab, data, rate))
        measured['valid_rate'] = measured['offered_per_s'] >= rate*.98
        if failed:
            # Preserve first errors even if every replay succeeds.
            before, _ = audit(lab, wanted, legacy=cohort == 'v11', label='before-retry-')
            save(lab.out/'before-retry.json', before)
            for i in failed:
                try:
                    lab.post(*data[i]).raise_for_status()
                except httpx.HTTPError as error:
                    measured.setdefault('retry_errors', []).append([i, type(error).__name__])
        states = lab.drain(max(0, 600-(time.perf_counter()-last)))
        drain = round(time.perf_counter()-last, 3)
    completion, timings = audit(lab, wanted, legacy=cohort == 'v11')
    deadline = time.monotonic()+3
    while len(observed) < completion['confirmed'] and time.monotonic() < deadline:
        time.sleep(.02)
    delays = delivery_timings(lab, timings, first, observed, last)
    stages = stage_timings(lab, data, timings)
    initial = min(first.values())
    minutes = [[row[1] for row in samples if n*60 <= row[0]-initial < (n+1)*60] for n in range(5)]
    means = [round(sum(values)/len(values), 2) for values in minutes if values]
    # For steady traffic flag a build-up spanning the entire five-minute interval.
    growth = len(means) == 5 and all(x < y for x, y in zip(means, means[1:])) and means[-1] > means[0]+20
    valid = measured['valid_rate']
    correct = not (measured['errors'] or completion['differences'] or states.get('pending') or states.get('running')
                   or not delays['timing_complete'] or drain > 600)
    result = dict(**hashes, **measured, **completion, **delays, **stages, drain_s=drain,
                  peak_backlog=max(r[1] for r in samples), lock_sample_peak=max(r[4] for r in samples),
                  longest_lock_query_ms=round(max(r[5] for r in samples), 3),
                  mean_depth_per_minute=means, backlog_growth=growth, correct=correct, valid=valid)
    if profile.startswith('burst'):
        met = measured['receiver_ms'].get('p95', float('inf')) <= 50
    elif profile == 'steady':
        met = not growth and delays['commit_ms'].get('worker', {}).get('p95', float('inf')) <= 500
    else:
        met = profile == 'cold' or (delays['cold_delivered_before_stop'] > 0
                                    and delays['commit_ms'].get('checkout', {}).get('p95', float('inf')) <= 1000)
    result.update(target_met=valid and correct and met)
    return result


def summarize(rows, profiles, repeats):
    groups, ratios, reduction_rows = {}, {}, {}
    # A low send rate invalidates timings only. Never hide a delivery failure
    # behind an otherwise successful retry at the requested rate.
    complete, correct, passed = True, all(r['correct'] for r in rows), True
    for profile in profiles:
        for cohort in COHORTS:
            accepted = [r for r in rows if r['profile'] == profile and r['cohort'] == cohort and r['valid']]
            key = profile+'-'+cohort
            if len(accepted) != repeats or {r['round'] for r in accepted} != set(range(1, repeats+1)):
                complete = False
                continue
            passed &= all(r['target_met'] for r in accepted)
            metrics = {}
            for field in ('receiver', 'worker', 'checkout'):
                times = [r['receiver_ms'] if field == 'receiver' else r['commit_ms'].get(field) for r in accepted]
                if all(times):
                    values = [t['p95'] for t in times]
                    metrics[field] = dict(median_p95=median(values), worst_p95=max(values), max=max(t['max'] for t in times))
            groups[key] = dict(**metrics, offered_min=min(r['offered_per_s'] for r in accepted),
                               drain_max=max(r['drain_s'] for r in accepted), peak=max(r['peak_backlog'] for r in accepted),
                               tickets=[r['confirmed'] for r in accepted], errors=sum(r['errors'] for r in accepted))
        scoped = [r for r in rows if r['profile'] == profile]
        if len({r['input_sha256'] for r in scoped}) != 1:
            correct = False
        if complete and correct:
            reduction_rows[profile] = reduction(sum(groups[profile+'-active']['tickets']),
                                                 sum(groups[profile+'-v11']['tickets']))
    if 'steady' in profiles and complete and correct:
        for key in ('receiver', 'worker'):
            floor = groups['steady-v11'].get(key, {}).get('median_p95')
            value = groups['steady-off'].get(key, {}).get('median_p95')
            if not floor or value is None:
                complete = False
                break
            ratio = value/floor
            ratios[key] = round(ratio, 4)
            passed &= ratio <= 1.25
    outcome = ('incomplete' if not complete else 'failed' if not correct else 'passed' if passed else 'performance_missed')
    return dict(outcome=outcome, complete=complete, correct=correct, groups=groups, off_to_v11=ratios,
                ticket_reduction=reduction_rows if correct and complete else {},
                invalid=[r['name'] for r in rows if not r['valid']])


def performance(suite):
    args = suite.args
    profiles = {'all': tuple(PROFILES), 'burst': ('burst20', 'burst1'), 'steady': ('steady',),
                'fair': ('cold', 'fair')}[args.profile]
    rows = []
    for index in range(args.rounds):
        for cohort in COHORTS[index % 3:] + COHORTS[:index % 3]:
            reference = None
            for profile in profiles:
                for attempt in range(1, 4):
                    name = f'{profile}-{index+1}-{cohort}-{attempt}'
                    print(stamp(), 'start', name, flush=True)
                    with suite.trial(name, cohort) as lab:
                        row = trial(lab, profile, cohort, args.seed)
                        row.update(profile=profile, cohort=cohort, round=index+1, attempt=attempt,
                                   name=name, finished=stamp())
                        if profile == 'cold':
                            reference = row['commit_ms'].get('checkout', {}).get('p95')
                        if profile == 'fair':
                            value = row['commit_ms'].get('checkout', {}).get('p95')
                            row['cold_p95_ratio'] = round(value/reference, 4) if reference and value else None
                            row['target_met'] &= bool(reference and value and value <= 2*reference)
                        rows.append(row)
                        save(lab.out/'summary.json', row)
                        save(suite.out/'rounds.json', rows)
                        print(name, row['offered_per_s'], row['receiver_ms'].get('p95'), row['commit_ms'],
                              row['errors'], row['differences'], row['valid'], row['target_met'], flush=True)
                    if row['valid']:
                        break
                else:
                    save(suite.out/'performance.json', summarize(rows, profiles, args.rounds))
                    raise RuntimeError('连续 3 次未达到发送速率，已保留无效轮次，请核对负载发生器。')
    result = summarize(rows, profiles, args.rounds)
    save(suite.out/'performance.json', result)
    return result

"""OpsPilot V1.1 隔离验收。仅使用合成告警、临时容器和本机回环端口。"""
import argparse
import asyncio
from collections import Counter
from contextlib import ExitStack
from datetime import datetime
import hashlib
import json
import math
from statistics import median
import os
from pathlib import Path
import platform
import secrets
import subprocess as sp
import sys
from tempfile import TemporaryDirectory
import time

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.rehearse_v1 import save, wait
from scripts.v11_lab import BASELINE, Bridge, Lab, PG_IMAGE, PG_POOL, REDIS_IMAGE, build, resources
from scripts.v11_replay import batches, expected, occurrence, relay_replay
from runtime.version import implementation_version


def distribution(values):
    data = sorted(values)
    if not data:
        return {}
    return {key: round(data[math.ceil(len(data)*p)-1], 3)
            for key, p in [('p50', .50), ('p95', .95), ('p99', .99), ('max', 1)]}


async def send(lab, data, rate):
    """Open-loop schedule. Track client lag separately from successful responses."""
    jobs, results = set(), []
    url = lab.go + '/api/v1/webhooks/alertmanager'
    payloads = [(name, json.dumps({'alerts': rows}, separators=(',', ':')).encode(),
                 len(rows)) for name, rows in data]
    if any(len(body) > 1 << 20 for _, body, _ in payloads):
        raise ValueError('webhook too large')
    limit = 256
    timeout = aiohttp.ClientTimeout(total=18)
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=limit),
                                     timeout=timeout, trust_env=False) as client:
        async def request(i, due):
            name, body, count = payloads[i]
            headers = {**lab.bearer(name), 'Content-Type': 'application/json'}
            t0 = time.perf_counter()
            try:
                async with client.post(url, headers=headers, data=body, allow_redirects=False) as r:
                    status = str(r.status)
                    answer = await r.json(content_type=None)
                    if r.status == 202 and (not isinstance(answer, dict) or answer.get('accepted') != count
                                            or answer.get('ignored') != 0 or answer.get('truncated') != 0):
                        status = 'count_mismatch'
            except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
                status = type(exc).__name__
            results.append((i, t0-start, (t0-due)*1000, (time.perf_counter()-t0)*1000, status, count))

        start, sent = time.perf_counter(), 0
        for i, (_, _, count) in enumerate(payloads):
            due = start + sent/rate
            while due > time.perf_counter():
                await asyncio.sleep(due-time.perf_counter())
            if len(jobs) >= limit:
                complete, jobs = await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
                for done in complete:
                    done.result()
            jobs.add(asyncio.create_task(request(i, due)))
            sent += count
        await asyncio.gather(*jobs)
    elapsed = time.perf_counter()-start
    ok = [r for r in results if r[4] == '202']
    launch_time = max(r[1] for r in results) - min(r[1] for r in results) + len(data[-1][1])/rate
    actual = sent / launch_time
    save(lab.out/'requests.json', sorted(results))
    first = {}
    for i, offset, *_ in sorted(results, key=lambda r: r[1]):
        name, items = data[i]
        for item in items:
            if item['status'] == 'firing':
                first.setdefault(occurrence(name, item), start + offset)
    last = start + max(row[1] for row in results)
    return dict(entries=sent, scheduled_per_s=rate, requests=len(data), http_status=dict(Counter(r[4] for r in results)),
                duration_s=round(elapsed, 4), offered_per_s=round(actual, 2),
                accepted_per_s=round(sum(r[5] for r in ok)/elapsed, 2), http_qps=round(len(ok)/elapsed, 2),
                client_lag_ms=distribution(r[2] for r in results),
                receiver_ms=distribution(r[3] for r in ok),
                errors=len(results)-len(ok), valid_rate=.95*rate <= actual <= 1.05*rate), [
                    r[0] for r in sorted(results) if r[4] != '202'], first, last


def trial(lab, kind, events, batch, rate, args):
    data = batches(kind, events, batch, args.seed)
    wanted = expected(data)
    save(lab.out/'input.json', data)
    save(lab.out/'expected.json', list(wanted.items()))
    mock = None
    if args.mock_ms is None:
        lab.start_web()
        observed = lab.watch_commits()
    else:
        mock = Bridge(lab, args.mock_ms)
    lab.start_go({'OPSPILOT_BRIDGE_URL': mock.url} if mock else None)
    if args.mode != 'off':
        wait('full observation window',
             lambda: lab.client.get(lab.go+'/readyz').json().get('hotspots') == 'ready', 85)
    # Exercise HTTP and DB paths without adding a warm-up ticket to measured data.
    for _ in range(3):
        lab.post('worker', []).raise_for_status()
    if kind == 'cold':
        rate /= 10
    result, failed, first, last = asyncio.run(send(lab, data, rate))
    with lab.database() as conn:
        stop_time = conn.execute('SELECT extract(epoch FROM clock_timestamp())::float8').fetchone()[0]
    if args.mode != 'off' and not mock:
        from scripts.v11_checks import summary
        result['hotspots_at_stop'] = {name:summary(lab, name) for name in ('worker','checkout')}
    if failed:
        # A missed response does not prove a rollback. Preserve the first audit
        # and replay exactly those requests, retaining all first-attempt errors.
        before, _ = lab.audit(wanted, mock)
        save(lab.out/'before-retry.json', before)
        retries = Counter()
        for i in failed:
            name, items = data[i]
            retries[lab.post(name, items).status_code] += 1
        result['retries'] = dict(retries)
    states = lab.drain(max(0, args.drain-(time.perf_counter()-last)))
    result.update(states=states, drain_s=round(time.perf_counter()-last, 3))
    audit, links = lab.audit(wanted, mock)
    result.update(audit)
    # Also preserve database-local timings for comparisons with older runs.
    finishes = [r[5] for r in links if r[5] is not None]
    if finishes:
        result['database_drain_s'] = round(max(0, max(finishes)-stop_time), 3)
    if mock:
        result['mock_receipts'] = len(mock.receipts)
        # A DB clock correction can distort the duration of a whole trial.
        # Measure each unique simulated receipt on the same clock as send().
        result['timing_complete'] = mock.receipts.keys() == mock.received_at.keys()
        if mock.received_at:
            origin = min(first.values())
            duration = max(mock.received_at.values()) - origin
            result['mock_per_s'] = round(len(mock.received_at)/max(.001, duration), 2)
            save(lab.out/'receipts.json', [(job, stamp-origin) for job, stamp in mock.received_at.items()])
    services = ('worker', 'checkout')
    result['commit_ms'] = {service: {} for service in services}
    if not mock:
        deadline = time.monotonic() + 2
        while len(observed) < audit['tickets'] and time.monotonic() < deadline:
            time.sleep(.01)
        samples = [(job, key[1], first[key], observed[job]) for key, job, *_ in links
                   if key in first and job in observed]
        result['timing_complete'] = len(samples) == len(observed) == audit['tickets']
        result['commit_source'] = 'client_send_to_pg_notify_monotonic'
        if samples:
            origin = min(first.values())
            duration = max(end for _, _, _, end in samples) - origin
            result['tickets_per_s'] = round(len(samples)/max(.001, duration), 2)
            save(lab.out/'commits.json', [(job, sent-origin, end-origin) for job, _, sent, end in samples])
        result['database_commit_ms'] = {}
        for name in services:
            result['database_commit_ms'][name] = distribution(
                (c-received)*1000 for key, job, received, c, attempt, end in links
                if c is not None and key[1] == name)
            result['commit_ms'][name] = distribution(
                (end-sent)*1000 for _, service, sent, end in samples if service == name)
        if kind in ('cold','fair'):
            cold = sorted(end for _, service, _, end in samples if service == 'checkout')
            origin = min(first.values())
            result['cold_while_sending'] = sum(end <= last for end in cold)
            result['cold_by_third'] = [
                sum(origin+(last-origin)*i/3 <= end < origin+(last-origin)*(i+1)/3 for end in cold)
                for i in range(3)]
            result['cold_max_gap_s'] = round(max((b-a for a,b in zip([origin]+cold, cold)), default=0), 4)
    if args.profile:
        lab.capture_plans()
    result['dispatch_ms'] = distribution(
        (end-received)*1000 for key, job, received, c, attempt, end in links if end)
    result['passed'] = not (result['errors'] or result['mismatch']) and (
        mock is not None or result['skips'] == {'NOT_AUTHORIZED': result['tickets']})
    result['target_met'] = (result['passed'] and result['valid_rate'] and result.get('timing_complete', True)
                            and result['receiver_ms']['p95'] <= 200 and result['drain_s'] <= args.drain)
    for name, url, headers in [('control', lab.go, lab.bearer('worker', 'ALERT_READ')),
                               ('workbench', lab.web, lab.headers['worker'])]:
        if name == 'workbench' and mock:
            continue
        r = lab.client.get(url+'/metrics', headers=headers).raise_for_status()
        (lab.out/(name+'.prom')).write_text(r.text, encoding='utf-8')
        result[name+'_counters'] = {line.split()[0]:float(line.split()[1]) for line in r.text.splitlines()
                                    if line.startswith('opspilot_') and line.split()[0].endswith('_total')}
    if not args.baseline and not failed:
        metric_targets = {'alerts_accepted':result['entries'], 'intake_requests':result['requests']+3,
                          'dispatch_created':result['new_jobs'], 'dispatch_completed':states.get('completed', 0),
                          'dispatch_attempts':result['dispatch_attempts']}
        result['counter_mismatches'] = [name for name,n in metric_targets.items()
            if result['control_counters'].get('opspilot_'+name+'_total') != n]
        result['passed'] &= not result['counter_mismatches']
        result['target_met'] &= result['passed']
    if kind in ('cold', 'fair') and args.mode == 'enforce':
        grants = result['control_counters']['opspilot_dispatch_permits_total']
        result['excess_permits'] = grants - result['dispatch_attempts']
        result['target_met'] &= result['excess_permits'] == 0
    if kind == 'fair':
        result['passed'] &= result['cold_while_sending'] > 0
        result['target_met'] &= result['passed']
        result['target_met'] &= all(result['cold_by_third'])
    return result


def summarize(trials):
    groups = {}
    for item in trials:
        groups.setdefault(item['name'].split('-', 1)[-1], []).append(item)
    summary = {}
    for key, rows in groups.items():
        entry = summary[key] = dict(rounds=len(rows), passed=all(r['passed'] for r in rows),
                                     errors=sum(r.get('errors', 0) for r in rows))
        if 'receiver_ms' not in rows[0]:
            continue
        entry['target_met'] = all(r['target_met'] for r in rows)
        measurements = {k:[r[k] for r in rows if k in r] for k in
                        ('offered_per_s','accepted_per_s','http_qps','tickets_per_s','mock_per_s',
                         'drain_s','cold_p95_ratio','cold_max_gap_s')}
        for n in ('p95','p99'):
            measurements['receiver_'+n] = [r['receiver_ms'][n] for r in rows if r['receiver_ms']]
        for name in ('worker', 'checkout'):
            for quantile in ('p95','max'):
                measurements[name+'_'+quantile] = [r['commit_ms'][name][quantile] for r in rows if r['commit_ms'][name]]
        for k, values in measurements.items():
            if values:
                worst = min if k.endswith(('_per_s','qps')) else max
                entry[k] = dict(median=round(median(values),3), worst=worst(values))
    return summary


def compare_cold(base, mixed):
    reference = base['commit_ms']['checkout'].get('p95')
    elapsed = mixed['commit_ms']['checkout'].get('p95')
    if reference and elapsed:
        mixed['cold_p95_ratio'] = round(elapsed/reference, 4)
        mixed['target_met'] &= base['target_met'] and elapsed <= 2*reference
    else:
        mixed['target_met'] = False


def workload(args):
    n = args.events
    if args.scenario == 'compare':
        return [('mixed', n, args.batch, args.rate)]
    if args.scenario == 'smoke':
        return [('mixed', 100, 10, 100)]
    if args.scenario == 'storm':
        return [('repeat', n, 20, 1000), ('mixed', n, 20, 1000),
                ('unique', n, 1, 1000), ('unique', n, 20, 1000)]
    if args.scenario == 'steady':
        return [('mixed', 30000, 20, 100), ('unique', 30000, 20, 100)]
    if args.scenario == 'fair':
        return [('cold', n, 1, args.rate), ('fair', n, 1, args.rate)]
    return [(args.scenario, n, args.batch, args.rate)]


def parse_args():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--scenario', choices=['smoke','storm','steady','fair','mixed','repeat','unique',
                                          'compare','recovery','admission','hotspots','ui','dashboard','relay',
                                          'rollback'], default='smoke')
    p.add_argument('--seed', type=int, default=42, help='输入种子，默认 42')
    p.add_argument('--events', type=int, default=10000, help='负载条目数，默认 10000，steady 固定 30000')
    p.add_argument('--batch', type=int, default=20, help='每次请求条目数，默认 20，组合场景自行指定')
    p.add_argument('--rate', type=int, default=1000, help='每秒条目数，steady 和 storm 各自固定')
    p.add_argument('--rounds', type=int, default=1, help='独立轮数，默认 1')
    p.add_argument('--drain', type=int, default=600, help='停发后最长排空等待秒数，默认 600')
    p.add_argument('--baseline', action='store_true', help='从 Git 读取 V1.0 接收器和工单端')
    p.add_argument('--workers', type=int, help='共享池大小，默认每路由串行')
    p.add_argument('--burst', type=int, help='共享令牌桶突发容量')
    p.add_argument('--mock-ms', type=int, help='用固定延迟的模拟回执代替实际建单，单位毫秒')
    p.add_argument('--batch-write', action='store_true', help='开启批写和单条语句优化')
    p.add_argument('--profile', action='store_true', help='采集隔离库的慢查询执行计划')
    p.add_argument('--mode', choices=['off','observe','enforce'], default='off')
    args = p.parse_args()
    if not (1 <= args.events <= 100000 and 1 <= args.batch <= 256 and 1 <= args.rate <= 5000
            and 1 <= args.drain <= 600 and 1 <= args.rounds <= 5):
        p.error('请输入 1～100000 条、每批 1～256 条、每秒 1～5000 条、排空 1～600 秒和 1～5 轮。')
    if args.baseline and (args.workers is not None or args.batch_write or args.mode != 'off'):
        p.error('基线仅支持串行派发，请关闭批写和 Redis。')
    if args.mock_ms is not None and not 0 <= args.mock_ms <= 2000:
        p.error('模拟延迟应为 0～2000 毫秒。')
    if args.scenario == 'compare' and (args.workers or args.batch_write or args.baseline or args.mode != 'off'):
        p.error('compare 自行设置串行、批写与 1、2、4 个 Worker。')
    if args.scenario in ('recovery','admission','hotspots','ui','dashboard','relay','rollback'):
        if args.mock_ms is not None or args.baseline:
            p.error('该场景需要 V1.1 实际建单端。')
        if args.scenario == 'hotspots' and args.mode != 'enforce':
            p.error('共享额度和 Redis 恢复演练需要 --mode enforce。')
        if args.scenario == 'ui' and args.mode == 'off':
            p.error('浏览器检查需要 --mode observe 或 --mode enforce。')
        if args.scenario == 'rollback' and args.mode != 'off':
            p.error('跨版本回退演练只使用两版共享的 PostgreSQL，请关闭 Redis。')
        if args.scenario == 'admission':
            if args.workers is None:
                args.workers = 4
            if args.mode != 'off':
                p.error('admission 独立验证 PostgreSQL 队列，请关闭 Redis。')
    if args.scenario == 'fair' and (args.events < 100 or args.events % 10):
        p.error('冷热对照条目数应为 10 的倍数且至少 100。')
    if args.workers is not None and not 1 <= args.workers <= 64:
        p.error('共享池大小应为 1～64。')
    if args.burst is not None and (args.mode == 'off' or not 1 <= args.burst <= 10000
                                  or args.scenario in ('hotspots', 'recovery', 'ui', 'dashboard', 'relay')):
        p.error('突发容量仅适用于开启 Redis 的负载场景，应为 1～10000。')
    if args.scenario == 'fair' and args.mock_ms is not None:
        p.error('冷热对照需要实际提交工单。')
    if not (ROOT/'front/agent_front/dist/index.html').is_file():
        p.error('请先构建工作台。')
    return args


def main():
    args = parse_args()
    out = ROOT/'output'/('opspilot-v11-'+datetime.now().strftime('%Y%m%d-%H%M%S-')+secrets.token_hex(2))
    out.mkdir(parents=True)
    print(out, flush=True)
    (ROOT/'tmp').mkdir(exist_ok=True)
    settings = dict(OPSPILOT_HOTSPOT_MODE=args.mode,
                    OPSPILOT_ALERT_BATCH_WRITE=str(args.batch_write).lower())
    if args.workers is not None:
        settings['OPSPILOT_DISPATCH_WORKERS'] = str(args.workers)
    if args.burst is not None:
        settings['OPSPILOT_DISPATCH_BURST'] = str(args.burst)
    variants = [('', settings)]
    if args.scenario == 'compare':
        variants = [('serial', settings), ('batch', dict(settings, OPSPILOT_ALERT_BATCH_WRITE='true'))]
        for size in ('1','2','4'):
            # Measure the pool size itself under a single busy route. S6 keeps
            # the default reserved slot for another route.
            variants.append(('pool'+size, dict(settings, OPSPILOT_ALERT_BATCH_WRITE='true',
                            OPSPILOT_DISPATCH_WORKERS=size, OPSPILOT_DISPATCH_PER_ROUTE=size)))
    report = dict(args=vars(args), outcome='blocked', trials=[], environment=dict(
        platform=platform.platform(), cpus=os.cpu_count(), python=platform.python_version(),
        processor=platform.processor(), go=sp.check_output(['go','version'], text=True).strip(),
        source=BASELINE if args.baseline else 'working-tree', control_pool_max=PG_POOL,
        postgres=PG_IMAGE, redis=REDIS_IMAGE if args.mode != 'off' else None,
        container_cpu_cap=2, container_memory_mb=512), relay=relay_replay())
    try:
        with TemporaryDirectory(dir=ROOT/'tmp', prefix='qa-build-') as tmp:
            exe = build(Path(tmp), out, args.baseline)
            report['build'] = hashlib.sha256(exe.read_bytes()).hexdigest()
            if args.scenario == 'rollback':
                (out/'baseline').mkdir()
                baseline = build(Path(tmp)/'baseline', out/'baseline', baseline=True)
                report['baseline_build'] = hashlib.sha256(baseline.read_bytes()).hexdigest()
            report['workbench_source'] = BASELINE if args.baseline else implementation_version()
            save(out/'summary.json', report)
            with resources(args.mode != 'off', args.profile) as servers:
                for i in range(args.rounds):
                    for (kind, events, batch, rate), (label, config) in (
                            (work, variant) for work in workload(args) for variant in variants):
                        name = f'{i+1}-{kind}-{batch}' + ('-'+label if label else '')
                        report['active_trial'] = name
                        print('开始验收', name, flush=True)
                        folder = out/name
                        folder.mkdir()
                        with ExitStack() as stack:
                            lab = Lab(stack, servers, exe, folder, config)
                            if kind in ('recovery','admission','hotspots','relay'):
                                from scripts.v11_checks import admission, hotspots, recovery, relay
                                result = {'hotspots':hotspots, 'admission':admission,
                                          'recovery':recovery, 'relay':relay}[kind](lab)
                            elif kind == 'rollback':
                                from scripts.v11_checks import rollback
                                result = rollback(lab, baseline)
                            elif kind == 'ui':
                                from scripts.v11_ui import ui
                                result = ui(lab)
                            elif kind == 'dashboard':
                                from scripts.v11_dashboard import dashboard
                                result = dashboard(lab)
                            else:
                                result = trial(lab, kind, events, batch, rate, args)
                            result['settings'] = config
                            if not args.baseline and args.mock_ms is None:
                                current_version = implementation_version()
                                if current_version != report['workbench_source']:
                                    result['workbench_source_changed'] = current_version
                                    result['target_met'] = False
                        report['trials'].append(dict(name=name, **result))
                        report.pop('active_trial')
                        if kind == 'fair':
                            compare_cold(*report['trials'][-2:])
                        report['summary'] = summarize(report['trials'])
                        print(json.dumps({k:v for k,v in report['trials'][-1].items()
                                          if k not in ('control_counters','workbench_counters','hotspots_at_stop')},
                                         ensure_ascii=False), flush=True)
                        save(out/'summary.json', report)
        report['outcome'] = 'passed' if all(t['passed'] for t in report['trials']) else 'failed'
        if any(not t.get('target_met',True) for t in report['trials']) and report['outcome'] == 'passed':
            report['outcome'] = 'performance_missed'
    finally:
        save(out/'summary.json', report)
    if report['outcome'] != 'passed':
        raise SystemExit(1)


if __name__ == '__main__':
    # Keep redirected JSON and Chinese console output in the same encoding.
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
    main()

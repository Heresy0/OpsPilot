"""Recheck completed V1.1 load-test archives offline, without starting any service."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
import sys
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from benchmarks.load import distribution
from benchmarks.alerts.run import summarize, workload
from benchmarks.alerts.replay import batches, expected, occurrence


def require(value, reason):
    if not value:
        raise ValueError(reason)


def read(folder, name):
    return json.loads((folder/(name+'.json')).read_bytes())


def timings(links, commits, first):
    """Compare timestamps on the sender's clock. DB time is only a diagnostic."""
    rows = {job: (tuple(key), received) for key, job, received, *_ in links}
    require(len(commits) == len(rows) and {r[0] for r in commits} == rows.keys(), '提交通知 ID 重复或缺失')
    samples = {'worker': [], 'checkout': []}
    order, slow = [], []
    for job, sent, end in commits:
        key, received = rows[job]
        require(abs(sent-first[key]) < .00001 and end >= sent, '提交通知时间不一致')
        samples[key[1]].append((end-sent)*1000)
        order.append((sent, received))
        if end-sent > 1:
            slow.append(sent)
    # Compare adjacent first-send batches. Different HTTP requests may arrive
    # out of order, so this is an observation, never a diagnosis of clock skew.
    order.sort()
    edges = {sent for (sent, before), (_, after) in zip(order, order[1:]) if after < before-1}
    return ({scope: distribution(values) for scope, values in samples.items()},
            {'over_1s': len(slow), 'over_1s_before_db_time_drop': sum(s in edges for s in slow),
             'db_time_drop_batches': len(edges)})


def verify_trial(folder, trial, kind, events, batch, args):
    raw = (folder/'input.json').read_bytes()
    data = json.loads(raw)
    require(data == [[scope, items] for scope, items in batches(kind, events, batch, args.seed)],
            '输入清单与种子或场景不一致')
    require(read(folder,'expected') == [[list(key), list(value)] for key, value in expected(data).items()],
            '预期结果与输入不一致')
    requests, links = read(folder,'requests'), read(folder,'links')
    require(len(data) == len(requests) == trial['requests'] and not trial['errors'], '请求数或首次响应异常')
    require(not read(folder,'diff') and not trial['mismatch'] and not trial.get('counter_mismatches'),
            '在线对账有差异')
    require(distribution(r[3] for r in requests) == trial['receiver_ms'], '接收延迟统计不一致')
    require(trial['http_status'] == {'202':len(requests)} and
            distribution(r[2] for r in requests) == trial['client_lag_ms'], '发压端计数不一致')
    first, count = {}, 0
    start = min(r[1] for r in requests)
    for index, (scope, entries) in enumerate(data):
        seq, offset, _, _, code, size = requests[index]
        require(index == seq and size == len(entries) and code == '202', '请求顺序、批量或响应异常')
        count += size
        for item in entries:
            key = occurrence(scope, item)
            first[key] = min(first.get(key, float('inf')), offset-start)
    require(count == trial['entries'], '通知条目数不符')
    rate = trial['scheduled_per_s']
    offered = count / (max(r[1] for r in requests) - start + requests[-1][5]/rate)
    require(round(offered, 2) == trial['offered_per_s'] and
            (.95*rate <= offered <= 1.05*rate) == trial['valid_rate'], '实际发出速率不符')
    jobs = {row[1] for row in links}
    require(None not in jobs and len(first) == len(links) == len(jobs) == trial['new_jobs']
            and {tuple(row[0]) for row in links} == first.keys(), '告警与任务未逐一对应')
    require(trial['instances'] == len(first) and trial['states'] == {'completed':len(jobs)}
            and sum(row[4] for row in links) == trial['dispatch_attempts'], '派发状态或尝试次数不符')
    result = dict(input_sha256=hashlib.sha256(raw).hexdigest(), requests=len(data), entries=count,
                  jobs=len(jobs), tickets=trial['tickets'], retries=trial['dispatch_attempts']-len(jobs))
    if args.mock_ms is None:
        require(trial['delivered'] == trial['tickets'] == len(jobs)
                and trial['skips'] == {'NOT_AUTHORIZED':len(jobs)}, '工单或诊断准入数量不符')
        records = read(folder,'commits')
        measured, tail = timings(links, records, first)
        require(measured == trial['commit_ms'], '建单延迟统计不一致')
        result.update(tail)
        key = 'tickets_per_s'
    else:
        records = read(folder,'receipts')
        require(len(records) == trial['mock_receipts'] == len(jobs) and {row[0] for row in records} == jobs
                and trial['tickets'] == trial['delivered'] == 0, '模拟回执与派发不符')
        key = 'mock_per_s'
    duration = max(row[-1] for row in records)
    require(round(len(jobs)/max(.001,duration),2) == trial[key], '吞吐量不符')
    return result


def verify(run):
    require(re.fullmatch(r'[0-9]{8}-[0-9]{6}-[a-f0-9]{4}', run), '请输入本机演练编号')
    path = ROOT/'output'/('opspilot-v11-'+run)
    report = read(path, 'summary')
    args = SimpleNamespace(**report['args'])
    require(args.scenario in ('smoke','mixed','unique','repeat','storm','steady','fair','compare'),
            '仅支持正常流量场景，故障演练请查看时间线')
    require(report['outcome'] in ('passed','performance_missed'), '仅复核完整且在线对账通过的报告')
    labels = ['-serial','-batch','-pool1','-pool2','-pool4'] if args.scenario == 'compare' else ['']
    cases = {f'{i+1}-{kind}-{batch}{suffix}':(kind,events,batch) for i in range(args.rounds)
             for kind,events,batch,_ in workload(args) for suffix in labels}
    trials = report['trials']
    require([trial['name'] for trial in trials] == list(cases), '缺少轮次或场景顺序不一致')
    require(trials and (report['outcome'] == 'passed') == all(t['target_met'] for t in trials),
            '逐轮目标与总结果不一致')
    require(summarize(trials) == report['summary'], '汇总统计与逐轮结果不一致')
    totals, inputs, groups = Counter(), {}, defaultdict(Counter)
    for trial in trials:
        name = trial['name']
        require(trial['passed'] and trial['timing_complete'] and 'workbench_source_changed' not in trial,
                '在线验收不完整或版本变化')
        values = verify_trial(path/name, trial, *cases[name], args)
        workload_key = '-'.join(name.split('-')[1:3])
        digest = values.pop('input_sha256')
        require(inputs.setdefault(workload_key, digest) == digest, '同场景各轮输入不一致')
        totals.update(values)
        groups[name.split('-',1)[1]].update(values)
    return dict(run=run, outcome=report['outcome'], totals=totals, inputs=inputs, groups=groups)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='离线复核已完成的流量演练。无需 Docker、数据库或模型。')
    parser.add_argument('runs', nargs='+', help='本机演练编号，可一次传入多个')
    try:
        results = [verify(run) for run in parser.parse_args().runs]
    except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
        raise SystemExit('归档复核失败，'+str(exc)) from None
    print(json.dumps(results, ensure_ascii=True, indent=2))
    if any(r['outcome'] != 'passed' for r in results):
        raise SystemExit(1)

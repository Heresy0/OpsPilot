"""按告警条目数调度请求，分别统计客户端调度延迟和接收器响应耗时。"""
import asyncio
from collections import Counter
import json
import math
import time

import aiohttp

from benchmarks.alerts.replay import occurrence
from scripts.rehearse_v1 import save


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

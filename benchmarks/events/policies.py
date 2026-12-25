"""T04～T06 共享指纹的隔离范围、严重度和固定窗口。"""
import secrets

from scripts.rehearse_v1 import save, wait
from benchmarks.alerts.checks import check
from benchmarks.alerts.lab import stop
from benchmarks.alerts.replay import occurrence
from .audit import compare_groups
from .lab import policy, rules
from .replay import Replay, SCOPE, load, recover, signal, submit


def add_rule(lab, name):
    path = lab.home/'routes.json'
    routes = load(path)
    routes['routes'][0]['rules'].append(name)
    save(path, routes)


def separate_routes(suite):
    """Simultaneous identical fingerprints, including a tenant with the same service."""
    with suite.trial('T04-isolation') as lab:
        path = lab.home/'routes.json'
        doc = load(path)
        routes = doc['routes']
        base = routes[0]
        for alias, params in (
            ('other-tenant', dict(source='qa-external', tenant_id='other', owner='eve')),
            ('other-env', dict(environment='production', owner='bob')),
        ):
            prefix = 'QA_'+alias.replace('-', '_').upper()+'_'
            lab.prefix[alias] = prefix
            for key in ('ALERT', 'BRIDGE', 'DEPLOYMENT', 'DEPLOYMENT_READ', 'ALERT_READ', 'RETRY'):
                lab.env[prefix+key+'_TOKEN'] = secrets.token_hex(32)
            routes.append(dict(base, prefix=prefix, **params))
        save(path, doc)
        additional = [dict(source=r['source'], service=r['service'], environment=r['environment'],
                    policies=[policy('record_only', rules=[r['rules'][0]])]) for r in routes[1:]]
        rules(lab, [policy('record_only')], extra=additional)
        lab.start_go()
        data, expected = [], {}
        names = ('worker', 'checkout', 'other-tenant', 'other-env')

        def send(name, route, offset):
            rows = [signal(i+offset, service=route['service']) for i in (1, 2)]
            for item in rows:
                item['labels'].update(tenant_id='spoof', owner='spoof', version='spoof')
                key = tuple(route[k] for k in ('source', 'service', 'environment'))+(item['fingerprint'],)
                expected[key] = (route['tenant_id'], route['owner'], route['version'])
            data.append((name, rows))
            submit(lab, rows, name)
        for name, route in zip(names, routes, strict=True):
            send(name, route, 0)
        stop(lab.receiver)
        base.update(version='v2', previous_versions=['v1'])
        save(path, doc)
        lab.start_go()
        send('worker', base, 10)
        save(lab.out/'input.json', data)
        save(lab.out/'expected.json', sorted(expected.items()))
        with lab.database() as db:
            actual = db.execute("""SELECT a.source,a.service,a.environment,a.fingerprint,
                e.tenant_id,e.owner_id,e.service_version,e.id::text FROM opspilot_control.event_alerts m
                JOIN opspilot_control.alerts a ON a.id=m.alert_id
                JOIN opspilot_control.events e ON e.id=m.event_id""").fetchall()
            check(not db.execute('SELECT 1 FROM opspilot_control.incident_jobs').fetchone(), '仅记录策略意外派发')
        wanted = {key: '/'.join(key[:3]+scope) for key, scope in expected.items()}
        observed = {row[:4]: row[7] for row in actual}
        diffs = compare_groups(wanted, observed)
        save(lab.out/'diff.json', diffs)
        check(not any(diffs.values()) and {row[:4]: row[4:7] for row in actual} == expected, '成员跨范围')
        eid = next(row[-1] for row in actual if row[4] == 'other')
        url = lab.go+'/internal/v1/events/'+eid
        local = dict(source='qa-worker', service='worker', environment='staging')
        foreign = dict(local, source='qa-external')
        headers = lab.bearer('worker', 'ALERT_READ')
        check(lab.client.get(url, params=local, headers=headers).status_code == 404
              and lab.client.get(url, params=foreign, headers=headers).status_code == 403
              and lab.client.get(url, params=foreign, headers=lab.bearer('other-tenant', 'ALERT_READ')).is_success,
              '同名服务跨租户读取')
        return dict(members=len(actual), events=len(set(observed.values())), differences=diffs)


def t04(suite):
    isolation = separate_routes(suite)
    with suite.trial('T04') as lab:
        trace = Replay(lab)
        add_rule(lab, 'NeedsResourceID')
        rules(lab, [policy(), policy(name='second', rules=['RecoveryFirst'])])
        lab.start_web()
        lab.start_go()
        first = [signal(i) for i in range(3)]
        second = [signal(i, 'RecoveryFirst') for i in range(3, 6)]
        separate = [signal(i, 'NeedsResourceID') for i in (6, 7)]
        trace.label(first, 'first', 'threshold')
        trace.label(second, 'second', 'threshold')
        trace.send(first+second+separate)
        result = trace.finish()
        check(result['confirmed'] == 4 and result['events'] == 2, '不同故障域错误关联')
        labels = {k: v[0] for k, v in trace.labels.items()}
        observed = {tuple(k): eid for k, eid, _ in load(lab.out/'links.json')['members'] if eid}
        a, b = (occurrence('worker', items[0]) for items in (first, second))
        observed[a], observed[b] = observed[b], observed[a]
        faults = compare_groups(labels, observed)
        save(lab.out/'injected-swap.json', faults)
        check(len(faults['merged']) == len(faults['split']) == 2, '对账器未识别等量成员互换')
        return dict(**result, isolation=isolation, injected_errors=faults, independent_resource_alerts=2)


def t05(suite):
    with suite.trial('T05') as lab:
        trace = Replay(lab)
        add_rule(lab, 'AlwaysTicket')
        rules(lab, [policy(window=30), policy('record_only', name='observe', rules=['RecoveryFirst']),
                    policy('immediate', name='urgent', rules=['AlwaysTicket'])])
        lab.start_web()
        lab.start_go()
        # A severe firing must create a job inside the same transaction.
        with lab.database() as db:
            for i, (level, reason) in enumerate([('critical', 'critical'), ('high', 'high'),
                                                ('vendor_new_level', 'unknown')]):
                item = signal(i, severity=level)
                trace.label([item], level, reason)
                trace.send([item])
                row = db.execute("""SELECT j.ticket_reason,j.created_at<e.accept_until FROM
                    opspilot_control.incident_jobs j JOIN opspilot_control.events e ON e.id=j.event_id
                    JOIN opspilot_control.alerts a ON a.id=j.alert_id WHERE a.fingerprint=%s""",
                    (item['fingerprint'],)).fetchone()
                check(row == (reason, True), '严重或未知等级未立即派发')
                trace.send([recover(item)])
            up, high = signal(11), signal(11, severity='high')
            trace.label([up], 'upgrade', 'high')
            trace.send([up]*20)
            check(trace.event()['dispatch'] == 'none', '重复触发达到阈值')
            trace.send([high, high, recover(high)])
            x, y = signal(12), signal(13)
            trace.label([x, y], 'threshold', 'threshold')
            trace.send([x, y, recover(x), recover(y)])
            early = signal(14)
            trace.label([early], 'early')
            trace.send([early, recover(early)])
            record = signal(15, 'RecoveryFirst')
            trace.label([record], 'history')
            trace.send([record, recover(record)])
            severe = signal(16, 'RecoveryFirst', severity='critical')
            trace.label([severe], 'critical-override', 'critical')
            trace.send([severe, recover(severe)])
            now = signal(17, 'AlwaysTicket')
            trace.label([now], 'now', 'immediate')
            trace.send([now])
            check(lab.drain(20) == {'completed': 7}, '严重告警、升级或即时策略漏派')
            manual = signal(18, 'RecoveryFirst')
            trace.label([manual], 'operator', 'manual')
            trace.send([manual])
            event = trace.event()
            check(event['dispatch'] == 'none', '仅记录事件自动建单')
            trace.action(event, 'ticket', 'manual-18')
            late = signal(19)
            trace.label([late], 'late', 'expiry')
            trace.send([late])
            trace.mark('waiting_for_natural_expiry')

            def sweep():
                return db.execute("""SELECT extract(epoch FROM (j.created_at-e.accept_until))::float8
                    FROM opspilot_control.incident_jobs j JOIN opspilot_control.events e ON e.id=j.event_id
                    WHERE j.ticket_reason='expiry'""").fetchone()
            delay = wait('natural expiry', sweep, 38)[0]
            trace.mark('swept', seconds_after_deadline=delay)
            check(0 <= delay <= 5, '补扫超过 5 秒或过早补单')
        result = trace.finish()
        check(result['confirmed'] == 9 and result['events'] == 11, '建单策略计数不符')
        return dict(**result, expiry_lag_s=delay)


def t06(suite):
    with suite.trial('T06') as lab:
        trace = Replay(lab)
        rules(lab, [policy(window=30)])
        lab.start_web()
        lab.start_go()
        later = dict(signal(1), startsAt='2026-01-01T00:00:30.000000000Z')
        earlier = signal(2)
        outside = dict(signal(3), startsAt='2025-12-31T23:59:59.999999999Z')
        trace.label([earlier, later], 'boundary', 'threshold')
        trace.send([later, earlier, outside])
        check(lab.drain(20) == {'completed': 2}, '源时间跨度边界处理错误')
        first = trace.event()
        eid = first['event_id']
        trace.send([recover(earlier), earlier])
        check(trace.event(eid)['active_count'] == 1, '首次恢复提前关闭事件')
        trace.send([recover(later), recover(later)])
        detail = trace.event(eid)
        check(detail['status'] == 'resolved' and detail['business_status'] == 'open' and detail['sealed_at'],
              '监控恢复意外结案')
        actions = trace.read('events/'+eid+'/timeline'+SCOPE)['items']
        check(any(row['action'] == 'member_excluded' for row in actions), '缺少源时间超界原因')
        again, other = signal(2, ns=1), signal(4)
        trace.label([again, other], 'recurrence', 'threshold')
        trace.send([again, other])
        lab.drain(20)
        second = trace.event()
        check(second['event_id'] != eid, '复发仍挂原事件')
        trace.action(second, 'seal', 'wrong-group', misgrouped=True)
        old = signal(5)
        trace.label([old], 'before-upgrade')
        trace.send([old])
        previous = trace.event()['event_id']
        stop(lab.receiver)
        rules(lab, [policy(window=30, revision=2)])
        lab.start_go()
        current = signal(6)
        trace.label([current], 'after-upgrade')
        trace.send([current, recover(old), recover(again)])
        check(trace.event(previous)['seal_reason'] == 'policy_disabled'
              and trace.event(second['event_id'])['active_count'] == 1, '原策略丢失恢复或误吸收新成员')
        trace.send([recover(current)])
        result = trace.finish()
        check(result['events'] == 4 and result['confirmed'] == 3, '生命周期对账不符')
        return result

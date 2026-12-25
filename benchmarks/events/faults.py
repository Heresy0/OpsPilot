"""T07～T08 多接收器竞争、延迟约束失败和真实的未知回执。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from scripts.rehearse_v1 import port, save, wait
from benchmarks.alerts.checks import check, retry
from benchmarks.alerts.lab import Bridge, stop
from .lab import policy, rules
from .replay import SCOPE, Replay, recover, signal, submit


def mixed_receivers(suite, first):
    """复现冷库上开关不同的接收器。两种策略都走真实 HTTP 与工单回执。"""
    with suite.trial('T07-'+first+'-first') as lab:
        trace = Replay(lab)
        rules(lab, [policy(window=30), policy('record_only', name='record', rules=['RecoveryFirst'], window=30)])
        lab.start_web()
        other = f'http://127.0.0.1:{port()}'
        disabled = {'OPSPILOT_EVENT_MODE': 'off'}
        if first == 'off':
            lab.start_go(disabled, url=other)
        active = lab.start_go()
        if first == 'active':
            lab.start_go(disabled, url=other)
        with lab.database() as db:
            for n, rule in enumerate(('WorkerDown', 'RecoveryFirst')):
                item, raised = signal(n, rule), signal(n, rule, severity='critical')
                trace.label([item], rule, 'critical')
                trace.send([item])
                trace.send([raised], url=other)
                job = db.execute("""SELECT e.id::text,j.id::text,j.ticket_reason,e.severity,e.active_count
                    FROM opspilot_control.alerts a JOIN opspilot_control.event_alerts m ON m.alert_id=a.id
                    JOIN opspilot_control.events e ON e.id=m.event_id
                    JOIN opspilot_control.incident_jobs j ON j.event_id=e.id AND j.alert_id=a.id
                    WHERE a.fingerprint=%s""", (item['fingerprint'],)).fetchone()
                check(job and job[2:] == ('critical', 'critical', 1), '严重升级确认时未生成原事件的派发任务')
                trace.mark('critical-202', rule=rule, event=job[0], job=job[1])
                trace.send([recover(raised)], url=other)
                for step in ('resolved-202', 'replayed-202'):
                    if step == 'replayed-202':
                        trace.send([recover(raised)])
                    state = db.execute("""SELECT e.status,e.active_count,e.peak_severity,j.id::text
                        FROM opspilot_control.events e JOIN opspilot_control.incident_jobs j
                        ON j.event_id=e.id WHERE e.id=%s""", (job[0],)).fetchone()
                    check(state == ('resolved', 0, 'critical', job[1]), '跨接收器恢复没有同步或派发 ID 被改写')
                    trace.mark(step, rule=rule, event=job[0], job=job[1], active=state[1])
            check(lab.drain(15) == {'completed': 2}, '严重派发未交付')
            quiet, live, record = signal(2), signal(3), signal(4, 'RecoveryFirst')
            trace.label([quiet], 'quiet')
            trace.send([quiet])
            trace.send([recover(quiet)], url=other)
            trace.label([live], 'deadline', 'expiry')
            trace.label([record], 'no-ticket')
            trace.send([live, record])
            stop(active)
            db.execute("""UPDATE opspilot_control.events SET opened_at=now()-interval '35 seconds',
                          accept_until=now()-interval '5 seconds'""")
            wait('off receiver expiry', lambda: db.execute("""SELECT count(*)=5 AND bool_and(sealed_at IS NOT NULL)
                FROM opspilot_control.events""").fetchone()[0], 8)
            trace.mark('off-only-expiry', first=first)
        result = trace.finish()
        check(result['events'] == 5 and result['reasons'] == {'critical': 2, 'expiry': 1}
              and result['confirmed'] == 3, '恢复后误派、漏扫或仅记录策略意外派发')
        return result


def t07(suite):
    modes = {first: mixed_receivers(suite, first) for first in ('off', 'active')}
    with suite.trial('T07') as lab:
        rules(lab, [policy(), policy(name='soon', rules=['RecoveryFirst'], window=30)])
        trace = Replay(lab)
        lab.start_web()
        other = f'http://127.0.0.1:{port()}'
        lab.start_go()
        lab.start_go(url=other)
        expire = signal(0, 'RecoveryFirst')
        trace.send([expire])
        due = trace.event()
        initial = signal(1)
        trace.send([initial])
        threshold = trace.event()
        check(threshold['event_id'] != due['event_id'], '两个策略未分离')
        foreign = 'events/'+threshold['event_id']+'?service=checkout&environment=staging'
        check(lab.get('checkout', foreign).status_code == 404, '其他服务可读取事件')
        rows = [[signal(i), initial, signal(i)] for i in range(2, 34)]
        gate = Barrier(34, timeout=15)

        def webhook(i):
            gate.wait()
            submit(lab, rows[i], url=other if i % 2 else lab.go)

        def manual(event):
            path = lab.web+'/api/v1/events/'+event['event_id']+'/ticket'+SCOPE
            payload = dict(expected_revision=event['revision'], request_key='concurrent', reason='值班员并发提单')
            gate.wait()
            reply = lab.client.post(path, json=payload, headers=lab.headers['worker'])
            again = lab.client.post(path, json=payload, headers=lab.headers['worker'])
            check(reply.status_code in (202, 409), '人工请求状态不符')
            if reply.status_code == 202:
                check(again.status_code == 200 and again.json()['replayed']
                      and again.json()['job_id'] == reply.json()['job_id'], '并发操作回执不符')
                return 'manual'
            check(again.status_code == 409, '过期修订未拒绝')
            return None

        with lab.database() as db, ThreadPoolExecutor(max_workers=34) as pool:
            with db.transaction():
                db.execute("""UPDATE opspilot_control.events SET opened_at=statement_timestamp()-interval '31 seconds',
                    accept_until=statement_timestamp()-interval '1 second' WHERE id=%s""", (due['event_id'],))
                futures = [pool.submit(webhook, index) for index in range(32)]
                first, second = pool.submit(manual, threshold), pool.submit(manual, due)
            for item in futures:
                item.result()
            wins = [first.result() or 'threshold', second.result() or 'expiry']
        trace.mark('race', processes=2, webhook_requests=32, manual_requests=2, winners=wins)
        for items in rows:
            trace.data.append(('worker', items))
            trace.label(items, 'race', wins[0])
        trace.label([expire], 'expire', wins[1])
        # Let either receiver complete the overdue scan, even when the first lost the lock.
        lab.drain(20)
        wait('overdue sweep', lambda: trace.event(due['event_id'])['sealed_at'], 8)
        result = trace.finish()
        check((result['instances'], result['members'], result['events'], result['confirmed']) == (34, 34, 2, 2),
              '并发产生重复派发或额外归属')
        return dict(**result, winners=wins, mixed_receivers=modes)


def commit_failure(lab, rows):
    """Raise only at COMMIT. Nothing from the entire transaction may leak."""
    with lab.database() as db:
        db.execute("""CREATE FUNCTION qa_reject() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'qa: commit rejected'; END $$;
            CREATE CONSTRAINT TRIGGER qa_at_commit AFTER INSERT ON opspilot_control.incident_jobs
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION qa_reject()""")
        try:
            response = lab.post('worker', rows)
            check(response.status_code == 503, '事务提交失败却返回成功')
            for table in ('alerts', 'events', 'event_alerts', 'incident_jobs', 'event_timeline'):
                check(not db.execute(f'SELECT 1 FROM opspilot_control.{table}').fetchone(), '回滚不完整')
        finally:
            db.execute("""DROP TRIGGER qa_at_commit ON opspilot_control.incident_jobs;
                          DROP FUNCTION qa_reject()""")


def t08(suite):
    with suite.trial('T08', OPSPILOT_DISPATCH_PER_ROUTE='1') as lab:
        trace = Replay(lab)
        proxy = Bridge(lab)
        settings = {'OPSPILOT_BRIDGE_URL': proxy.url}
        lab.start_web()
        lab.start_go(settings)
        a, b = signal(1), signal(2)
        commit_failure(lab, [a, b])
        trace.mark('deferred_commit_failure', status=503, rolled_back=True)
        trace.label([a, b], 'lost', 'threshold')
        proxy.mode = 'drop'
        trace.send([a, b])
        check(lab.drain(45) == {'completed': 1}, '丢回执任务未恢复')
        event = trace.event()
        lost = event['incident_id']
        check([(job, mode) for job, mode, _ in proxy.attempts] == [(lost, 'drop'), (lost, 'ok')],
              '丢回执后派发 ID 改变')
        trace.mark('drop_and_replay', job=lost)
        trace.send([recover(a), recover(b)])

        proxy.mode = 'reject'
        c, d, e = signal(3), signal(4), signal(5)
        trace.label([c, d, e], 'reject', 'threshold')
        trace.send([c, d, e])
        check(lab.drain(15) == {'completed': 1, 'failed': 1}, '永久拒绝处理失败')
        with lab.database() as db:
            aid, jid, code = db.execute("""SELECT m.alert_id::text,j.id::text,j.last_error
                FROM opspilot_control.incident_jobs j JOIN opspilot_control.event_alerts m USING(event_id)
                JOIN opspilot_control.events v ON v.id=m.event_id WHERE j.state='failed'
                AND m.alert_id<>v.primary_alert_id AND m.alert_id<>j.alert_id""").fetchone()
        check(code == 'BRIDGE_PAYLOAD_REJECTED' and not trace.event().get('incident_id'), '假确认工单')
        check(retry(lab, 'checkout', aid).status_code == 409, '跨服务重试成功')
        check(retry(lab, 'worker', aid).status_code == 202, '普通成员无法重试')
        check(retry(lab, 'worker', aid).status_code == 409, '重复重试')
        check(lab.drain(20) == {'completed': 2}, '人工重试未完成')
        with lab.database() as db:
            audit = db.execute("""SELECT actor,previous_error,attempt FROM opspilot_control.retry_audit
                                  WHERE job_id=%s""", (jid,)).fetchall()
        check(audit == [('alice', code, 1)] and trace.event()['incident_id'] == jid, '重试审计不符')
        trace.mark('manual_retry', member=aid, job=jid, audit=audit)
        trace.send([recover(c), recover(d), recover(e)])

        proxy.mode = 'hold_receipt'
        x, y = signal(6), signal(7)
        trace.label([x, y], 'restart', 'threshold')
        trace.send([x, y])
        check(proxy.blocked.wait(15), '未形成已落库但未知回执')
        stop(lab.receiver)
        proxy.resume.set()
        with lab.database() as db:
            original, lease, attempt = db.execute("""SELECT id::text,lease_token::text,attempt
                FROM opspilot_control.incident_jobs WHERE state='running'""").fetchone()
        with lab.database('incident') as db:
            digest = db.execute('SELECT alert_delivery_digest FROM incidents WHERE id=%s', (original,)).fetchone()
        check(digest and digest[0] and attempt == 1 and lease, '旧租约或工单丢失')
        trace.mark('interrupted_after_commit', job=original, attempt=attempt)
        lab.start_go(settings)
        trace.send([x, y, signal(7, severity='critical'), recover(y)])
        check(lab.drain(85) == {'completed': 3}, '重启后原租约未回收')
        with lab.database('incident') as db:
            check(db.execute('SELECT alert_delivery_digest FROM incidents WHERE id=%s', (original,)).fetchone()
                  == digest, '重试发送了变化的载荷')
        check([mode for job, mode, _ in proxy.attempts if job == original] == ['hold_receipt', 'ok'],
              '续派任务 ID 变化或重复')
        save(lab.out/'bridge-attempts.json', proxy.attempts)
        trace.mark('reclaimed', job=original)
        result = trace.finish()
        check(result['confirmed'] == 3 and result['automatic_records'] == 3, '故障重试触发重复准入')
        return dict(**result, network_attempts=len(proxy.attempts), permanent_retries=1)

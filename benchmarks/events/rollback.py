"""T12 双库同时停写。备份只存于本轮目录，恢复到独立数据库或新集群。"""
from contextlib import contextmanager, ExitStack
import re
import subprocess
import time

from psycopg import sql

from scripts.rehearse_v1 import save, wait
from benchmarks.alerts.checks import check, retry, state
from benchmarks.alerts.lab import Bridge, FLAGS, clean_env, stop
from .audit import audit, truth
from .lab import PortablePG, fingerprint, policy, portable, rules, stamp
from .policies import add_rule
from .replay import Replay, recover, signal

DATABASES = ('OPSPILOT_CONTROL_DSN', 'POSTGRES_DSN')


def halted(lab):
    check(lab.receiver.poll() is not None and lab.backend.poll() is not None,
          '备份及还原要求先停止接收器和调度器')


def stop_both(lab):
    stop(lab.receiver)
    lab.stop_web()
    halted(lab)


def inventory(lab, legacy):
    tables = {'control': ['alerts', 'route_owners', 'incident_jobs', 'retry_audit'],
              'incident': ['incidents', 'diagnosis_queue']}
    if not legacy:
        tables['control'] += ['event_alerts', 'events', 'event_timeline']
        tables['incident'] += ['event_ticket_links']
    result = {}
    for name, names in tables.items():
        with lab.database(name) as conn:
            for table in names:
                prefix = 'opspilot_control.' if name == 'control' else ''
                rows = conn.execute(f'SELECT to_jsonb(t)::text FROM {prefix}{table} AS t ORDER BY 1').fetchall()
                result[table] = dict(count=len(rows), sha256=fingerprint(rows))
    return result


def pg_tool(container, stream, *, db, restore):
    check(re.fullmatch(r'[a-f0-9]{64}', container) and re.fullmatch(r'[a-z0-9_]+_test', db),
          '只允许演练容器和专用测试库')
    args = (['docker', 'exec', '-i', container, 'pg_restore', '-U', 'postgres', '-d', db,
             '--exit-on-error', '--no-owner', '--no-privileges'] if restore else
            ['docker', 'exec', container, 'pg_dump', '-U', 'postgres', '-Fc', '-d', db])
    with stream.open('rb' if restore else 'wb') as handle:
        subprocess.run(args, env=clean_env(), stdin=handle if restore else subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL if restore else handle, check=True, timeout=120,
                       creationflags=FLAGS)


class Pair:
    def __init__(self, lab, legacy):
        halted(lab)
        self.legacy = legacy
        start = time.monotonic()
        self.snapshot = inventory(lab, legacy)
        self.names = {key: lab.env[key].rsplit('/', 1)[1] for key in DATABASES}
        folder = lab.home/('before' if legacy else 'mixed')
        folder.mkdir()
        with lab.database() as db:
            cut = db.execute('SELECT clock_timestamp()').fetchone()[0].isoformat()
            self.jobs = {jid: (aid, state) for jid, aid, state in db.execute(
                'SELECT id::text,alert_id::text,state FROM opspilot_control.incident_jobs')}
        if isinstance(lab.pg, PortablePG):
            self.source = lab.pg.cold_copy(folder/'data')
            method = 'cold_cluster_copy'
        else:
            self.source = {key: folder/(name+'.dump') for key, name in self.names.items()}
            for key, db in self.names.items():
                pg_tool(lab.pg, self.source[key], db=db, restore=False)
            method = 'pg_dump'
        self.record = dict(cutoff=cut, method=method, backup_s=round(time.monotonic()-start, 3),
                           inventory=self.snapshot, jobs=self.jobs)

    @contextmanager
    def restore(self, lab):
        halted(lab)
        start = time.monotonic()
        original = {key: lab.env[key] for key in DATABASES}
        with ExitStack() as stack:
            if isinstance(lab.pg, PortablePG):
                _, dsn, _ = stack.enter_context(portable(lab.pg.folder, self.source))
                target = {key: dsn+name for key, name in self.names.items()}
            else:
                target = {}
                db = stack.enter_context(lab.admin())
                for key, name in self.names.items():
                    new = 'restored_'+name
                    db.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(new)))
                    stack.callback(db.execute, sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(new)))
                    pg_tool(lab.pg, self.source[key], db=new, restore=True)
                    target[key] = lab.dsn+new
            check(all(target[k] != original[k] for k in DATABASES), '禁止覆盖原库')
            lab.env.update(target)
            try:
                check(self.snapshot == inventory(lab, self.legacy), '备份还原后的表内容与停写时不符')
                self.record.update(restored=stamp(), restore_s=round(time.monotonic()-start, 3),
                                   inventory_match=True)
                yield
            finally:
                stop_both(lab)
                lab.env.update(original)


def t12(suite):
    with suite.trial('T12', 'v11', OPSPILOT_DISPATCH_PER_ROUTE='1') as lab:
        trace = Replay(lab)
        proxy = Bridge(lab)
        settings = {'OPSPILOT_BRIDGE_URL': proxy.url}
        add_rule(lab, 'Urgent')
        lab.start_web()
        lab.start_go(settings)
        old, failed = signal(1), signal(2)
        trace.send([old])
        check(lab.drain(20) == {'completed': 1}, '旧单未交付')
        old_id = state(lab, old)[1]
        proxy.mode = 'reject'
        trace.send([failed])
        check(lab.drain(20).get('failed') == 1, '缺少可审计的旧失败任务')
        aid, failed_id = state(lab, failed)[:2]
        stop_both(lab)
        before = Pair(lab, True)
        trace.mark('pre_upgrade_backup', **before.record)
        lab.exe = suite.current
        rules(lab, [policy(window=30), policy('record_only', name='record', rules=['RecoveryFirst']),
                    policy('immediate', name='urgent', rules=['Urgent'])])
        lab.start_web()
        lab.start_go(settings)
        check(retry(lab, 'worker', aid).status_code == 202 and lab.drain(15) == {'completed': 2}
              and state(lab, failed)[1] == failed_id, 'V1.1 原任务未按原 ID 续派')
        a, b = signal(3), signal(4)
        trace.label([a, b], 'confirmed', 'threshold')
        trace.send([a, b])
        check(lab.drain(20) == {'completed': 3}, '事件工单未确认')
        trace.action(trace.event(), 'seal', 'before-off', misgrouped=True)
        pending, record, unknown = signal(5), signal(6, 'RecoveryFirst'), signal(7, 'Urgent')
        trace.label([pending], 'outstanding', 'expiry')
        trace.label([record], 'recorded')
        trace.label([unknown], 'uncertain', 'immediate')
        trace.send([pending, record])
        proxy.mode = 'hold_receipt'
        trace.send([unknown])
        check(proxy.blocked.wait(15), '未形成未知回执')
        stop(lab.receiver)
        proxy.resume.set()
        lab.stop_web()
        mixed = Pair(lab, False)
        trace.mark('pre_switch_backup', **mixed.record)
        running = [jid for jid, (_, state) in mixed.jobs.items() if state == 'running']
        check(len(running) == 1 and mixed.snapshot['incidents']['count'] == 4, '回退输入不符')
        lab.env.update(OPSPILOT_EVENT_MODE='off')
        with mixed.restore(lab):
            lab.start_web()
            lab.start_go(settings)
            trace.mark('switch_off', unknown_job=running[0], restore_s=mixed.record['restore_s'])
            trace.send([old, a, recover(b), recover(unknown), record, signal(8)])
            with lab.database() as db:
                check(not db.execute('SELECT 1 FROM opspilot_control.events WHERE sealed_at IS NULL').fetchone(),
                      '关闭开关后仍可接受新成员')
                wait('outstanding threshold', lambda: db.execute("""SELECT 1 FROM opspilot_control.incident_jobs
                    WHERE ticket_reason='expiry'""").fetchone(), 40)
            result = trace.finish()
            check(result['confirmed'] == 6 and result['events'] == 4, '开关回退丢失责任或重复建单')
            with lab.database() as db:
                replayed = dict(db.execute("""SELECT id::text,alert_id::text FROM opspilot_control.incident_jobs
                    WHERE state='completed'""").fetchall())
                check(all(replayed.get(job) == entry[0] for job, entry in mixed.jobs.items()), '旧任务 ID 或锚点被替换')
                check(db.execute("""SELECT count(*) FROM opspilot_control.event_timeline
                    WHERE action='misgrouped' AND actor='alice'""").fetchone()[0] == 1, '丢失人工操作记录')
                check(db.execute('SELECT count(*) FROM opspilot_control.retry_audit').fetchone()[0] == 1,
                      '丢失旧任务重试记录')
            check([mode for job, mode, _ in proxy.attempts if job == running[0]] == ['hold_receipt', 'ok'],
                  '还原后的未知回执未按原 ID 核查')
            delta = sorted(replayed.keys()-before.jobs.keys())
            save(lab.out/'delta.json', dict(incremental_jobs=delta, retained_event_links=True,
                                           action='review_before_legacy_cutover'))
        # V1.1 is started only against its pre-upgrade backup. Never flatten
        # the post-cutoff member ledger into separate legacy alerts.
        lab.exe = suite.previous
        with before.restore(lab):
            lab.start_web()
            lab.start_go(settings)
            check(trace.read('incidents/'+old_id)['id'] == old_id, '旧版本读不到备份工单')
            check(state(lab, failed)[1:3] == (failed_id, 'failed'), '旧版本未保留待处理任务')
            check(retry(lab, 'worker', aid).status_code == 202 and lab.drain(20) == {'completed': 2},
                  '旧版本人工重试失败')
            restored, _ = audit(lab, truth([('worker', [old, failed])]), legacy=True, label='legacy-')
            check(not restored['differences'] and state(lab, failed)[1] == failed_id, '旧版本双库对账不符')
            trace.mark('restored_legacy', restore_s=before.record['restore_s'], delta_count=len(delta))
        return dict(**result, legacy=before.record, mixed=mixed.record, legacy_confirmed=restored['confirmed'],
                    incremental_jobs=len(delta), unknown_receipts=1, production_cutover=False)

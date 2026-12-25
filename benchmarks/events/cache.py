"""T09 只操作本次演练拥有的缓存进程，事件归属始终在 PostgreSQL 验证。"""
from contextlib import contextmanager
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory

from scripts.rehearse_v1 import ROOT, docker, port, wait
from benchmarks.alerts.checks import check, metrics, summary
from benchmarks.alerts.lab import FLAGS, clean_env, stop
from .lab import policy, rules
from .policies import add_rule
from .replay import Replay, recover, signal

RATES = dict(OPSPILOT_DISPATCH_RATE='5', OPSPILOT_DISPATCH_STORM_RATE='3',
             OPSPILOT_DISPATCH_LOCAL_RATE='2', OPSPILOT_DISPATCH_BURST='2')


class Cache:
    """User-supplied redis-server binary, never a connection to an existing Redis."""
    def __init__(self, executable, home):
        self.exe = Path(executable).resolve(strict=True)
        self.home, self.address, self.child = home, port(), None

    def start(self):
        if self.child is not None:
            raise RuntimeError('缓存进程尚未退出')
        args = [str(self.exe), '--bind', '127.0.0.1', '--port', str(self.address), '--protected-mode', 'yes',
                '--save', '', '--appendonly', 'no', '--maxmemory', '128mb', '--databases', '16']
        with (self.home/'redis.log').open('ab') as log:
            self.child = subprocess.Popen(args, cwd=self.home, env=clean_env(), stdout=log,
                                         stderr=subprocess.STDOUT, creationflags=FLAGS)

        def ready():
            if self.child.poll() is not None:
                raise RuntimeError('临时 Redis 启动失败')
            try:
                with socket.create_connection(('127.0.0.1', self.address), timeout=1) as client:
                    client.sendall(b'PING\r\n')
                    return client.recv(32) == b'+PONG\r\n'
            except OSError:
                return False
        wait('temporary Redis', ready, 12)

    def stop(self):
        if self.child is not None:
            stop(self.child)
            self.child = None


@contextmanager
def local_cache(executable):
    with TemporaryDirectory(dir=ROOT/'tmp', prefix='qa-v12-cache-') as temp:
        instance = Cache(executable, Path(temp))
        try:
            instance.start()
            yield instance, instance.address
        finally:
            instance.stop()


@contextmanager
def disconnected(lab):
    cache = lab.cache[0]
    if isinstance(cache, Cache):
        cache.stop()
        try:
            yield
        finally:
            cache.start()
    else:
        docker('stop', '-t', '3', cache, env=clean_env())
        try:
            yield
        finally:
            docker('start', cache, env=clean_env())


def health(lab):
    return lab.client.get(lab.go+'/readyz').raise_for_status().json()['hotspots']


def meter(trace, label):
    lab = trace.lab
    counters = metrics(lab, lab.go)
    values = {k: int(counters['opspilot_dispatch_'+k+'_total']) for k in
              ('limited', 'would_limit', 'permits', 'firing', 'manual', 'expiry', 'created')}
    trace.mark(label, health=health(lab), counters=values, snapshot=summary(lab))
    return values


def simple(suite, mode):
    with suite.trial('T09-'+mode, OPSPILOT_HOTSPOT_MODE=mode, **RATES) as lab:
        trace = Replay(lab)
        lab.start_web()
        lab.start_go()
        if mode == 'off':
            check(summary(lab)['quality'] == 'disabled', '已关闭模式仍然读取 Redis')
        else:
            wait('complete enforcement window', lambda: health(lab) == 'ready', 85)
        group = [signal(1), signal(2)]
        trace.label(group, 'group', 'threshold')
        trace.send(group+[signal(n, 'RecoveryFirst') for n in range(10, 28)])
        result = trace.finish()
        values = meter(trace, mode)
        check(result['confirmed'] == values['created'] == values['firing'] == 19
              and (values['limited'] > 0) == (mode == 'enforce'), '限流状态或派发总数不符')
        return dict(**result, counters=values)


def observe(suite):
    with suite.trial('T09-observe', OPSPILOT_HOTSPOT_MODE='observe', **RATES) as lab:
        trace = Replay(lab)
        add_rule(lab, 'Independent')
        rules(lab, [policy(window=30), policy('record_only', name='record', rules=['RecoveryFirst'])])
        lab.start_web()
        lab.start_go()
        wait('complete observe window', lambda: health(lab) == 'ready', 85)
        meter(trace, 'ready')
        expires, manual = signal(1), signal(2, 'RecoveryFirst')
        trace.label([expires], 'deadline', 'expiry')
        trace.label([manual], 'record', 'manual')
        trace.send([expires])
        trace.send([manual])
        record = trace.event()
        wait('completed firing bucket', lambda: summary(lab)['total']['firing'] == 2, 14)
        trace.action(record, 'ticket', 'manual-no-firing')
        wait('expiry without notification', lambda: metrics(lab, lab.go)['opspilot_dispatch_expiry_total'] == 1, 36)
        check(lab.drain(15) == {'completed': 2}, '人工与到期派发未交付')
        meter(trace, 'quiet')
        totals = summary(lab)['total']
        check(totals['new_jobs'] == 0 and totals['new_instances'] == totals['new_events']
              == totals['new_members'] == totals['firing'] == 2, '人工或到期计入了触发任务桶')
        with lab.database() as db:
            check(not db.execute("""SELECT 1 FROM opspilot_control.incident_jobs j
                JOIN opspilot_control.alerts a ON floor(extract(epoch FROM a.received_at)/5)
                =floor(extract(epoch FROM j.created_at)/5) LIMIT 1""").fetchone(), '人工或到期桶中存在触发通知')
        trace.send([recover(expires), recover(manual)])
        x, y, z = [signal(n) for n in range(3, 6)]
        trace.label([x, y, z], 'interrupted', 'threshold')
        trace.send([x])
        with disconnected(lab):
            wait('degraded cache', lambda: health(lab) == 'degraded', 15)
            wait('visible gap', lambda: summary(lab)['quality'] == 'degraded', 8)
            meter(trace, 'offline')
            trace.send([x, y])
            check(lab.drain(15) == {'completed': 3}, '断连阻断到达阈值的派发')
        wait('warming cache', lambda: health(lab) == 'warming', 15)
        meter(trace, 'recovering')
        check(summary(lab)['state'] == 'UNKNOWN', '缓存刚上线即错误显示正常')
        trace.send([z])
        wait('full window after recovery', lambda: health(lab) == 'ready', 85)
        trace.send([signal(n, 'Independent') for n in range(10, 28)])
        result = trace.finish()
        values = meter(trace, 'complete')
        check(values['would_limit'] > 0 and not values['limited'], '观察模式发生实际限流')
        check(values['manual'] == values['expiry'] == 1 and values['firing'] == 19
              and values['created'] == result['confirmed'] == 21, '三类派发对账有差异')
        return dict(**result, counters=values)


def t09(suite):
    disabled = simple(suite, 'off')
    observed = observe(suite)
    limited = simple(suite, 'enforce')
    check(disabled['input_sha256'] == limited['input_sha256'] and disabled['confirmed'] == limited['confirmed'],
          '限流改变了输入或最终结果')
    return dict(outcome='passed', off=disabled, observe=observed, enforce=limited)

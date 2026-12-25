"""T01～T03 固定基线、重投、独立标注分组、真实双库派发。"""
import random

from benchmarks.events.upgrade import replay as upgrade
from benchmarks.alerts.checks import check
from benchmarks.alerts.replay import batches
from .audit import reduction
from .lab import COHORTS
from .replay import Replay, recover, signal


def t01(suite):
    with suite.trial('T01-upgrade', 'v11', OPSPILOT_DISPATCH_PER_ROUTE='1') as lab:
        before = upgrade(lab, suite.current)
    with suite.trial('T01-off', 'off') as lab:
        trace = Replay(lab)
        lab.start_web()
        lab.start_go()
        for name, items in batches('mixed', 100, 10, suite.args.seed):
            trace.send(items, name)
        result = trace.finish()
        check((result['firing'], result['events'], result['confirmed']) == (100, 0, 10), '旧入口不兼容')
    return dict(outcome='passed', upgrade=before, smoke=result)


def t02(suite):
    with suite.trial('T02') as lab:
        trace = Replay(lab)
        lab.start_web()
        lab.start_go()
        a, b, c = [signal(1, ns=n) for n in (1, 2, 3)]
        trace.label([a, b], 'adjacent', 'threshold')
        for _ in range(100):
            trace.send([a]*100)
        first = trace.event()
        check(first['total_count'] == first['active_count'] == 1 and first['dispatch'] == 'none',
              '重投改变成员或产生派发')
        trace.mark('repeated', notifications=10000, event=first['event_id'])
        trace.send([recover(c), c, b, recover(a), recover(a), a])
        check(trace.event()['active_count'] == 1, '晚到的触发错误地重开了实例')
        trace.send([recover(b), recover(b), a, b, c])
        result = trace.finish()
        check((result['instances'], result['members'], result['confirmed']) == (3, 2, 1), '相邻纳秒实例对账失败')
        return result


def labelled_rounds(seed):
    rng = random.Random(seed)
    for i in range(100):
        members = [signal(i*10+n, ns=n) for n in range(10)]
        firing = members*10
        rng.shuffle(firing)
        yield f'fault-{i:03}', firing, [recover(item) for item in members]


def t03(suite):
    results = {}
    for mode in COHORTS:
        with suite.trial('T03-'+mode, mode) as lab:
            trace = Replay(lab)
            lab.start_web()
            lab.start_go()
            with lab.database() as db:
                for label, firing, recoveries in labelled_rounds(suite.args.seed):
                    if mode == 'active':
                        trace.label(firing, label, 'threshold')
                    trace.send(firing)
                    trace.send(recoveries)
                    check(not db.execute("""SELECT EXISTS(SELECT FROM opspilot_control.alerts
                        WHERE status<>'resolved')""").fetchone()[0], '下一轮开始前还有活动实例')
                    if mode == 'active':
                        check(not db.execute("""SELECT EXISTS(SELECT FROM opspilot_control.events
                            WHERE status<>'resolved' OR sealed_at IS NULL)""").fetchone()[0], '上一轮事件未关闭')
                    trace.mark('round_resolved', label=label)
            result = results[mode] = trace.finish(legacy=mode == 'v11')
            check((result['firing'], result['recoveries'], result['instances']) == (10000, 1000, 1000),
                  '标注通知总数不符')
            check((result['events'], result['confirmed']) == ((100, 100) if mode == 'active' else (0, 1000)),
                  '标注事件数或工单数不符')
    check(len({row['input_sha256'] for row in results.values()}) == 1, '三组输入不同')
    ratio = reduction(results['active']['confirmed'], results['v11']['confirmed'])
    check(ratio == results['active']['compression'] == .9, '降噪结果不符')
    return dict(outcome='passed', cohorts=results, ticket_reduction=ratio)

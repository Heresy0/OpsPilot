"""统一场景索引。专项测试使用另一对独立测试库，不与 HTTP 路径共用数据。"""
import re
import subprocess
import sys

from scripts.rehearse_v1 import ROOT, save
from benchmarks.alerts.checks import check
from benchmarks.alerts.lab import FLAGS, clean_env
from .baseline import t01, t02, t03
from .cache import t09
from .diagnosis import t10
from .faults import t07, t08
from .lab import policy, rules
from .policies import t04, t05, t06
from .replay import Replay, recover, signal
from .rollback import t12


def smoke(suite):
    with suite.trial('smoke') as lab:
        trace = Replay(lab)
        rules(lab, [policy(rules=['WorkerDown', 'RecoveryFirst'])])
        lab.start_web()
        lab.start_go()
        a, b = signal(1), signal(2, 'RecoveryFirst')
        trace.label([a, b], 'one', 'threshold')
        trace.send([a]*21)
        check(trace.event()['dispatch'] == 'none', '重复触发改变阈值')
        trace.send([b, recover(a)])
        check(lab.drain(20) == {'completed': 1}, '主工单未交付')
        event = trace.event()
        trace.send([recover(b)])
        detail = trace.event(event['event_id'])
        check(detail['status'] == 'resolved' and detail['business_status'] == 'open', '恢复与结案状态错误')
        result = trace.finish()
        return dict(**result, event_id=event['event_id'], incident_id=event['incident_id'])


def t11(suite):
    from .ui import browser
    with suite.trial('T11') as lab:
        return dict(outcome='passed', **browser(lab))


CASES = dict(smoke=smoke, T01=t01, T02=t02, T03=t03, T04=t04, T05=t05, T06=t06, T07=t07,
             T08=t08, T09=t09, T10=t10, T11=t11, T12=t12)

TESTS = {
    'T01': ('^(TestControlMigrations|TestEventConstraints|TestDeliverySamples)$',
            ['tests.storage.test_event_migrations']),
    'T06': ('^(TestEventLifecycle|TestEventPolicy|TestEventPolicyRuleLimit|TestEventExactOccurrenceLookup|'
            'TestMemberStatsOtherReceiverChangesWindowAndLevels|TestEventRollbackAndRestart)$', []),
    'T07': ('^(TestEventTicketCompetition|TestExpiredEventTicketCompetition|TestEventConcurrency|'
            'TestReceiverModeChanges|TestReceiverOffKeepsFutureDeadlines|TestReceiverMixedBatchIsAtomic|'
            'TestReceiverWaitsForConcurrentMembership|TestReceiverRejectsInconsistentHistory)$', []),
    'T08': ('^(TestEventAPIAndDelivery|TestPostgresAlertJobs|TestGroupedSingletonCommitAndRollback)$', []),
    'T10': ('^TestEventSnapshot$', ['tests.storage.test_operations', 'tests.workflow.test_event_context']),
}


def completed_tests(name, text, selection=None):
    if name == 'go':
        passed = re.findall(r'^--- PASS: (\w+)', text, re.MULTILINE)
        expected = set(re.findall(r'Test\w+', selection))
        return len(passed) if set(passed) == expected and '--- SKIP:' not in text else 0
    # A test can emit a checkpoint log before unittest prints "ok". The final
    # runner summary is stable even when the individual result spans lines.
    total = re.search(r'^Ran (\d+) tests? in ', text, re.MULTILINE)
    if not total or not re.search(r'^OK$', text, re.MULTILINE):
        return 0
    return int(total.group(1))


def supplemental(suite, key):
    tests, modules = TESTS[key]
    with suite.trial(key+'-tests') as lab:
        env = clean_env()
        env.pop('OPSPILOT_QUEUE', None)
        env.update(INCIDENT_TEST_POSTGRES_DSN=lab.env['POSTGRES_DSN'],
                   OPSPILOT_CONTROL_TEST_DSN=lab.env['OPSPILOT_CONTROL_DSN'],
                   GOPROXY='off', GOMAXPROCS='2', PYTHONDONTWRITEBYTECODE='1')
        commands = {'go': ['go', '-C', 'control', 'test', '-count=1', '-v', '-run', tests, './...']}
        if modules:
            commands['python'] = [sys.executable, '-m', 'unittest', '-v', *modules]
        counts = {}
        for name, command in commands.items():
            path = lab.out/(name+'.log')
            with path.open('wb') as log:
                result = subprocess.run(command, env=env, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                                        timeout=240, creationflags=FLAGS)
            text = path.read_text(encoding='utf-8', errors='replace')
            count = completed_tests(name, text, tests)
            check(not result.returncode and count,
                  f'{key} 专项测试未完成，请查看 {path.name}')
            counts[name] = count
        return counts


def run(suite, key):
    details = {}
    if key in TESTS:
        details['tests'] = supplemental(suite, key)
    report = dict(**CASES[key](suite), **details)
    save(suite.out/(key+'.json'), report)
    return report

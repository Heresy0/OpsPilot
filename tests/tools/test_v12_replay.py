"""Check the offline oracle independently of the actual event implementation."""
from collections import Counter
from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from benchmarks.events.run import MATRIX, parse_args
from benchmarks.alerts.replay import occurrence
from benchmarks.events.audit import Expected, artifacts, audit, compare_groups, reduction, truth
from benchmarks.events.baseline import labelled_rounds
from benchmarks.events.lab import COHORTS, fingerprint, manifest
from benchmarks.events.performance import corpus, delivery_timings, stage_timings, summarize
from benchmarks.events.replay import recover, signal
from benchmarks.events.rollback import pg_tool
from benchmarks.events.scenarios import CASES, completed_tests

ROOT = Path(__file__).resolve().parents[2]


class GeneratorTests(unittest.TestCase):
    def test_manifest_tracks_shared_load_generator_and_event_workload(self):
        with patch('benchmarks.events.lab.subprocess.check_output', return_value='revision'):
            inputs = manifest()
        sources = inputs['sources']
        for path in ('benchmarks/load.py', 'benchmarks/alerts/replay.py', 'benchmarks/events/run.py',
                     'benchmarks/events/performance.py', 'fixtures/v12/expected.json'):
            self.assertIn(path, sources)
        self.assertNotIn('scripts/rehearse_v12.py', sources)
        self.assertEqual(inputs['source_sha256'], fingerprint(sources))

    def test_cli_accepts_only_owned_resources_and_known_workloads(self):
        self.assertEqual(set(CASES), {'smoke', *MATRIX})
        self.assertEqual(len(MATRIX), 12)
        args = parse_args([])
        self.assertEqual((args.scenario, args.seed, args.rounds), ('smoke', 42, 3))
        for argv in (['--seed', '1'], ['--rounds', '0'], ['--dsn', 'postgresql://localhost/db'],
                     ['--url', 'http://example.invalid'], ['--scenario', 'T13']):
            with self.subTest(argv=argv), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                parse_args(argv)

    def test_runner_count_handles_logs_and_detects_missing_or_skipped_tests(self):
        output = 'test_a ... ok\ntest_b ... checkpoint saved\nok\nRan 2 tests in 1s\n\nOK\n'
        self.assertEqual(completed_tests('python', output), 2)
        self.assertEqual(completed_tests('python', output.replace('OK', 'OK (skipped=1)')), 0)
        selected = '^(TestOne|TestTwo)$'
        go = '--- PASS: TestOne (0.12s)\n--- PASS: TestTwo (1.02s)\n'
        self.assertEqual(completed_tests('go', go, selected), 2)
        self.assertEqual(completed_tests('go', go.replace('TestOne', 'TestOther'), selected), 0)
        self.assertEqual(completed_tests('go', go+'    --- SKIP: TestTwo/db\n', selected), 0)

    def test_same_fingerprint_nanoseconds_and_recovery_first(self):
        a, b, c = (signal(1, ns=n) for n in (101, 102, 103))
        keys = [occurrence('worker', row) for row in (a, b, c)]
        expected = truth([('worker', [a]*10000+[recover(c), c, b, recover(a), recover(a), a])],
                         {k: ('indexed', 'threshold') for k in keys})
        self.assertEqual(expected, {keys[0]: Expected('resolved', 'indexed', True, 'threshold'),
                                    keys[1]: Expected('firing', 'indexed', True, 'threshold'),
                                    keys[2]: Expected('resolved', None, False)})
        self.assertIsNone(reduction(0, 0))
        self.assertEqual(reduction(100, 1000), .9)

    def test_independent_round_labels_are_never_sent(self):
        labels, data = {}, []
        for group, firing, recoveries in labelled_rounds(42):
            raised = Counter(occurrence('worker', item) for item in firing)
            closed = {occurrence('worker', item) for item in recoveries}
            self.assertEqual(len(raised), 10)
            self.assertEqual(set(raised.values()), {10})
            self.assertEqual(set(raised), closed)
            self.assertFalse(labels.keys() & closed)
            self.assertTrue(all(item['status'] == 'resolved' for item in recoveries))
            self.assertNotIn(group, json.dumps(firing))
            labels.update({key: (group, 'threshold') for key in closed})
            data.extend([('worker', firing), ('worker', recoveries)])
        self.assertEqual((len(data), len(labels), len(set(labels.values()))), (200, 1000, 100))
        with TemporaryDirectory() as tmp:
            a = artifacts(Path(tmp), data, truth(data))
            b = artifacts(Path(tmp), data, truth(data, labels))
            self.assertEqual(a['input_sha256'], b['input_sha256'])
            self.assertNotEqual(a['expected_sha256'], b['expected_sha256'])

    def test_cohorts_share_offered_inputs_and_same_cold_service(self):
        fair, groups, rate = corpus('fair', 42)
        cold, other, low = corpus('cold', 42)
        self.assertEqual([entry for entry in fair if entry[0] == 'checkout'], cold)
        self.assertEqual((len(fair), len(groups), len(cold), other, rate, low), (3000, 2700, 300, {}, 200, 20))
        steady, labels, rate = corpus('steady', 42)
        self.assertFalse(labels)
        self.assertEqual((len(steady), len(steady[0][1]), rate), (1500, 20, 100))
        self.assertTrue(all(item['labels']['alertname'] == 'RecoveryFirst' for _, items in steady for item in items))
        a, ga, _ = corpus('burst20', 42)
        b, gb, _ = corpus('burst1', 42)
        self.assertEqual([r for _, rows in a for r in rows], [r for _, rows in b for r in rows])
        self.assertEqual(ga, gb)
        self.assertEqual(len(ga), 10000)

    def test_public_example_matches_frozen_indexing_policy_and_is_expired(self):
        fixture = json.loads((ROOT/'fixtures/v12/inputs.json').read_bytes())
        route, = json.loads((ROOT/'examples/opspilot-v12-events.json').read_bytes())['routes']
        self.assertEqual(route['policies'], [fixture['policy']])
        self.assertEqual(route['source'], fixture['route']['source'])
        policy, = json.loads((ROOT/'examples/opspilot-v12-automation.json').read_bytes())
        self.assertTrue(policy['allow_events'])
        self.assertTrue(policy['expires_at'].startswith('2000-'))

    @patch('benchmarks.events.rollback.subprocess.run')
    def test_restore_rejects_unknown_container_and_production_target(self, run):
        for container, target in (('pg', 'control_test'), ('a'*64, 'production'), ('b'*64, 'a;drop_test')):
            with self.assertRaises(RuntimeError):
                pg_tool(container, None, db=target, restore=True)
        run.assert_not_called()


class AuditTests(unittest.TestCase):
    def test_swapped_members_missing_and_unexpected(self):
        expected = dict(a='first', b='first', c='second', d='second')
        ok = dict(a='left', b='left', c='right', d='right')
        self.assertFalse(any(compare_groups(expected, ok).values()))
        broken = compare_groups(expected, dict(ok, b='right', d='left'))
        self.assertEqual(len(broken['merged']), 2)
        self.assertEqual(len(broken['split']), 2)
        other = compare_groups(expected, dict(a='left', z='left', c='right', d='right'))
        self.assertEqual((other['missing'], other['unexpected']), (['b'], ['z']))

    def setUp(self):
        self.lab = SimpleNamespace(out=Path(self.enterContext(TemporaryDirectory())))
        item = signal(1, ns=42)
        key = self.key = occurrence('worker', item)
        source, service, env, fp, second, ns = key
        self.wanted = {key: Expected('firing', 'label', True, 'manual')}
        scope = ('qa', 'alice', source, service, env, 'v1')
        symptoms = f'异常 于 {second}.{ns:09d}Z 触发，告警指纹 {fp}。'
        self.rows = dict(
            alerts=[('a', *key, 'firing', 'v1', 7.)], members={'a': 'e'},
            events=[('e', *scope, 'a', 'firing', 1, 1, 3, 'medium')],
            jobs=[('j', 'a', 'completed', 2, 8., 11., 'e', 2, 'manual')],
            links={'j': ('e', 2, 'manual', *scope)},
            tickets=[('j', 'qa', 'alice', 'worker', 'staging', 'v1', symptoms, 10.)],
            queue=[('j', 'skipped', 'NOT_AUTHORIZED', 0)], runs=0)

    def verify(self, **changes):
        with patch('benchmarks.events.audit.read_databases', return_value=tuple(dict(self.rows, **changes).values())):
            return audit(self.lab, self.wanted)

    def test_ledger_must_include_matching_anchor_owner_receipt_and_budget(self):
        result, _ = self.verify()
        self.assertFalse(result['differences'])
        cases = [('links', {}, 'ticket_link'), ('members', {}, 'missing'), ('tickets', [], 'missing_ticket'),
                 ('queue', [], 'auto_admission'), ('runs', 1, 'unexpected_runs'),
                 ('queue', [('j', 'waiting', None, 8)], 'unexpected_budget'),
                 ('jobs', self.rows['jobs']*2, 'wrong_or_duplicate_job'),
                 ('jobs', [('j', 'a', 'running', 1, 8., 11., 'e', 2, 'manual')], 'unconfirmed_job'),
                 ('jobs', [('j', 'a', 'completed', 1, 8., 11., 'e', 4, 'manual')], 'job_revision')]
        for field, value, reason in cases:
            with self.subTest(field=field, reason=reason):
                self.assertIn(reason, self.verify(**{field: value})[0]['differences'])
        for index in (2, 5, 6):
            ticket = list(self.rows['tickets'][0])
            ticket[index] = 'bob' if index == 2 else 'v2' if index == 5 else ticket[index].replace('042Z', '041Z')
            self.assertIn('ticket_scope_or_anchor', self.verify(tickets=[ticket])[0]['differences'])

    def test_saved_ledger_can_reconstruct_ticket_anchor_after_cleanup(self):
        self.verify()
        ledger = json.loads((self.lab.out/'links.json').read_bytes())
        key, eid, aid = ledger['members'][0]
        self.assertEqual((key, eid, aid), (list(self.key), 'e', 'a'))
        jid, trigger = ledger['jobs'][0][:2]
        self.assertEqual((trigger, ledger['links'][jid][0], ledger['events'][0][7]), (aid, eid, aid))
        self.assertEqual(ledger['anchors'][jid][-2:], [list(self.key[-2:]), self.key[3]])
        self.assertNotIn('告警指纹', json.dumps(ledger, ensure_ascii=False))

    def test_dispatch_stages_use_database_clock_and_split_the_cold_service(self):
        requests = [[0, 0, 1, 20, '202', 1], [1, .01, 3, 10, '202', 1], [2, .02, 5, 5, '503', 1]]
        (self.lab.out/'requests.json').write_text(json.dumps(requests))
        data = [('worker', []), ('checkout', []), ('worker', [])]
        db = self.lab.database = MagicMock()
        db.return_value.__enter__.return_value.execute.return_value.fetchall.return_value = [
            ('hot', 101., 108.), ('cold', 201., 204.)]
        timings = [('hot', 'worker', 98., 100., 105., 107., 1, None, []),
                   ('cold', 'checkout', 199., 200., 203., 203., 1, None, []),
                   ('missing', 'worker', 250., 251., 252., 253., 1, None, [])]
        stats = stage_timings(self.lab, data, timings)
        self.assertEqual((stats['peak_in_flight'], stats['missing_stage_times']), (2, 1))
        cold = stats['stages_ms']['checkout']
        self.assertEqual([cold[k]['p95'] for k in ('client_lag', 'receiver', 'decision_to_control',
                         'control_to_incident', 'incident_to_receipt')], [3, 10, 1000, 2000, 1000])
        self.assertEqual(stats['stages_ms']['worker']['receiver']['p50'], 20)
        raw = json.loads((self.lab.out/'stages.json').read_bytes())
        self.assertEqual(raw['missing'], ['missing'])
        self.assertEqual(raw['rows'][1], ['cold', 'checkout', 200., 201., 203., 204.])

    def test_delivery_separates_monotonic_sender_and_database_clocks(self):
        _, timings = self.verify()
        recorded = delivery_timings(self.lab, timings, {self.key: 12.}, {'j': 12.5}, 14.)
        self.assertEqual(recorded['commit_ms']['worker']['p95'], 500)
        self.assertEqual([recorded[name+'_ms']['p95'] for name in
                         ('arrival_to_decision', 'decision_to_commit', 'arrival_to_commit')], [1000, 2000, 3000])
        missing = delivery_timings(self.lab, timings, {self.key: 12.}, {}, 14.)
        self.assertFalse(missing['timing_complete'])
        self.assertFalse(missing['commit_ms'])


class PerformanceTests(unittest.TestCase):
    @staticmethod
    def row(cohort, n, intake, delivery=100):
        return dict(cohort=cohort, profile='steady', name=f'steady-{n}-{cohort}', round=n, valid=True,
                    correct=True, target_met=True, receiver_ms=dict(p95=intake, max=intake+3),
                    commit_ms={'worker': dict(p95=delivery, max=delivery+10)}, offered_per_s=100,
                    drain_s=.25, peak_backlog=20, confirmed=30000, input_sha256=fingerprint([]), errors=0)

    def setUp(self):
        self.rows = [self.row(cohort, n, t) for n, t in enumerate([8, 10, 32], 1) for cohort in COHORTS]

    def test_compare_medians_keep_slowest_and_invalid_rounds(self):
        self.rows.append(dict(self.rows[0], valid=False, target_met=False, name='low_rate'))
        result = summarize(self.rows, ['steady'], 3)
        self.assertEqual(result['outcome'], 'passed')
        self.assertEqual(result['invalid'], ['low_rate'])
        self.assertEqual(result['off_to_v11'], {'receiver': 1, 'worker': 1})
        self.assertEqual(result['groups']['steady-active']['receiver'], {'median_p95': 10, 'worst_p95': 32, 'max': 35})
        self.assertEqual(summarize(self.rows[1:], ['steady'], 3)['outcome'], 'incomplete')

    def test_invalid_load_cannot_mask_delivery_errors(self):
        self.rows.append(dict(self.rows[0], valid=False, correct=False, name='low_with_error'))
        result = summarize(self.rows, ['steady'], 3)
        self.assertEqual(result['invalid'], ['low_with_error'])
        self.assertEqual(result['outcome'], 'failed')
        self.assertFalse(result['ticket_reduction'])

    def test_no_silent_success_on_duplicate_round_or_different_corpus(self):
        self.rows[0].update(round=2)
        self.assertEqual(summarize(self.rows, ['steady'], 3)['outcome'], 'incomplete')
        self.rows[0].update(round=1, input_sha256='changed')
        self.assertEqual(summarize(self.rows, ['steady'], 3)['outcome'], 'failed')

    def test_performance_miss_and_wrong_receipt_are_distinct(self):
        for row in self.rows:
            if row['cohort'] == 'off':
                row['receiver_ms']['p95'] *= 1.3
        slow = summarize(self.rows, ['steady'], 3)
        self.assertEqual((slow['outcome'], slow['off_to_v11']['receiver']), ('performance_missed', 1.3))
        self.rows[0].update(correct=False)
        wrong = summarize(self.rows, ['steady'], 3)
        self.assertEqual(wrong['outcome'], 'failed')
        self.assertFalse(wrong['ticket_reduction'])


if __name__ == '__main__':
    unittest.main()

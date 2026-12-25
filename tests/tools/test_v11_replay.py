"""Test the load generator and the independent oracle, without Docker."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from benchmarks.alerts.lab import Lab, claim_sql, resources
from benchmarks.alerts.replay import alert, batches, expected, reconcile, occurrence, relay_replay
from benchmarks.alerts.report import timings, verify
from benchmarks.alerts.run import compare_cold, summarize, wait_for_hotspots
from benchmarks.load import distribution


class V11ReplayTests(unittest.TestCase):
    def test_hotspot_warmup_records_transitions_and_waits_for_ready(self):
        client = Mock()
        client.get.return_value.json.side_effect = [
            {'hotspots': state} for state in ('warming', 'warming', 'degraded', 'ready')
        ]
        with TemporaryDirectory() as directory, patch('scripts.rehearse_v1.time.sleep'):
            lab = SimpleNamespace(client=client, go='http://127.0.0.1', out=Path(directory))
            wait_for_hotspots(lab)
            changes = json.loads((lab.out / 'warmup.json').read_bytes())
        self.assertEqual([row['status'] for row in changes], ['warming', 'degraded', 'ready'])

    def test_archive_reports_slow_tickets_on_sender_clock_and_detects_missing_receipts(self):
        a = occurrence('worker', alert(1))
        b = occurrence('worker', alert(2))
        links = [(a,'first',100), (b,'second',97)]
        commits = [('first',0,1.5), ('second',.2,.22)]
        first = {a:0, b:.2}
        samples, tail = timings(links, commits, first)
        self.assertEqual(samples['worker']['max'], 1500)
        self.assertEqual(tail, {'over_1s':1,'over_1s_before_db_time_drop':1,'db_time_drop_batches':1})
        for forged in [commits[:1], commits[:1]*2, [commits[0],('second',0,.22)]]:
            with self.subTest(forged=forged), self.assertRaises(ValueError):
                timings(links, forged, first)

    @patch('benchmarks.alerts.report.read')
    def test_offline_checks_reject_external_paths_and_partial_campaigns(self, read):
        for item in ('../output', 'https://example.invalid/', '20261219-181313-abcd/..'):
            with self.subTest(item=item), self.assertRaises(ValueError):
                verify(item)
        read.assert_not_called()
        read.return_value = dict(args={'scenario':'storm','events':10000,'rounds':3},
                                 trials=[], outcome='passed')
        with self.assertRaisesRegex(ValueError, '缺少轮次'):
            verify('20261219-181313-abcd')

    @patch('benchmarks.alerts.lab.docker')
    def test_profiles_separate_readiness_from_claims_and_discard_query_text(self, docker):
        claim = claim_sql(Path(__file__).resolve().parents[2])
        self.assertIn('$4::bigint', claim)
        self.assertNotIn('sqlc.arg', claim)
        queries = ('WITH next_job AS (SELECT 1)', 'WITH pending AS (SELECT 1), next_job AS (SELECT 1)',
                   'SELECT EXISTS (SELECT 1 FROM opspilot_control.incident_jobs)', 'SELECT unrelated',
                   claim, '-- name: Dispatchable :one\nSELECT (EXISTS (SELECT 1))::bool')
        docker.return_value = ''.join('log plan:\n'+json.dumps({'Query Text': q, 'Plan': {'number': i}})
                                      +'\n' for i, q in enumerate(queries))
        with TemporaryDirectory() as directory:
            out = Path(directory)
            Lab.capture_plans(SimpleNamespace(pg='test', out=out))
            self.assertEqual(json.loads((out/'slow-plans.json').read_bytes()), [{'number':0},{'number':1},{'number':4}])
            self.assertEqual(json.loads((out/'slow-readiness-plans.json').read_bytes()), [{'number':2},{'number':5}])

    @patch('benchmarks.alerts.lab.start_container')
    @patch('benchmarks.alerts.lab.docker')
    def test_external_context_cannot_start_a_container(self, docker, start):
        for address in ('ssh://example.invalid', 'tcp://192.0.2.8:2376', 'npipe:////server/pipe/other'):
            docker.return_value = address
            with self.subTest(address=address), self.assertRaisesRegex(RuntimeError, '外部主机'):
                with resources(True):
                    self.fail('remote resources were used')
        start.assert_not_called()

    def test_bad_reference_or_missing_samples_cannot_hide_a_cold_regression(self):
        def result(value, valid=True):
            return {'commit_ms': {'checkout': {'p95':value}}, 'target_met': valid}
        for base, mixed, ok in [(result(10), result(20), True), (result(10), result(20.001), False),
                                (result(10,False), result(2), False), (result(0), result(2), False),
                                (result(10), result(0), False)]:
            compare_cold(base,mixed)
            self.assertIs(mixed['target_met'], ok)

    def test_report_keeps_failure_and_slowest_trial(self):
        trials = [dict(name=f'{i}-unique-1', passed=True, target_met=n<200, accepted_per_s=1000-n,
                       receiver_ms=distribution([n]*100),
                       commit_ms={'worker':distribution([n*2]),'checkout':{}})
                  for i,n in enumerate([40,15,256],1)]
        report = summarize(trials)['unique-1']
        self.assertFalse(report['target_met'])
        self.assertEqual(report['receiver_p95'], {'median':40,'worst':256})
        self.assertEqual(report['worker_max']['worst'], 512)
        self.assertEqual(report['accepted_per_s']['worst'], 744)

    def test_fixed_seed_and_distribution(self):
        for scenario, distinct in [('repeat', 1), ('mixed', 1000), ('unique', 10000)]:
            data = batches(scenario, 10000, 20, 42)
            self.assertEqual(len(data), 500)
            self.assertEqual(data, batches(scenario, 10000, 20, 42))
            self.assertEqual(len(expected(data)), distinct)
        data = batches('fair', 1000, 1, 42)
        self.assertEqual(sum(service == 'checkout' for service, rows in data), 100)

    def test_recovery_first_never_creates_a_job(self):
        first = alert(3)
        recovered = dict(first, status='resolved', endsAt='2026-01-02T00:00:00Z')
        later = alert(3, ns=1)
        wanted = expected([('worker', [recovered, first, later])])
        self.assertEqual(len(wanted), 2)
        self.assertEqual(wanted[occurrence('worker', first)], ('resolved', False))
        self.assertEqual(expected([('worker', [first, recovered])])[occurrence('worker', first)],
                         ('resolved', True))
        self.assertNotEqual(occurrence('worker', first), occurrence('checkout', first))

    def test_missing_misrouted_and_extra_tickets_are_not_success(self):
        item = alert(7)
        key = occurrence('worker', item)
        wanted = {key: ('firing', True)}
        actual = [(key, 'firing', 'job1', 'completed')]
        tickets = {'job1': ('qa', 'alice', 'worker', 'staging', item['fingerprint'], *key[-2:])}
        self.assertFalse(reconcile(wanted, actual, tickets))
        self.assertTrue(reconcile(wanted, [], tickets))
        self.assertTrue(reconcile(wanted, actual, {}))
        self.assertTrue(reconcile(wanted, actual, dict(tickets, other=tickets['job1'])))
        self.assertTrue(reconcile(wanted, actual, {'job1': ('qa', 'bob', *tickets['job1'][2:])}))
        self.assertTrue(reconcile(wanted, actual, {'job1': (*tickets['job1'][:-1], 1)}))
        self.assertTrue(reconcile(wanted, actual, {'job1': (*tickets['job1'][:4], 'wrong', *key[-2:])}))
        self.assertTrue(reconcile(wanted, actual + actual, tickets))

    def test_offline_snapshot_is_not_a_webhook_benchmark(self):
        sent = []
        report = relay_replay(sent.append)
        self.assertEqual(report['delivered'], ['firing', 'resolved'])
        self.assertEqual([row['sent'] for row in report['timeline']], [1,0,0,1])
        self.assertEqual([row['offset_s'] for row in report['timeline']], [0,15,30,45])
        self.assertEqual(occurrence('worker',sent[0]), occurrence('worker',sent[1]))
        self.assertEqual(report['rounds'], 4)

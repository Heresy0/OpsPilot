"""联合诊断只信任带有正确回执的受限快照。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from api.auth import Principal
from evidence.contracts import Evidence, EvidenceRef
from evidence.model_view import evidence_view
from evidence.observations import source_statement
from incidents.contracts import DiagnosisRequest
from incidents.support import IncidentError
from providers.bound import catalog
from providers.errors import ProviderError
from providers.registry import ServiceBinding, ServiceRegistry
from storage.recovery import digest
from storage.runs import MemoryRunStore
from tests.event_support import deliver, event_sample
from tests.support import TestConfig
from evidence.events import event_gaps
from workflow.event_context import EventSnapshot, freeze_event
from workflow.service import WorkflowService
from agents.outcome import only_event_signals, only_scrape_failure
from agents.simulation import ScriptedModel


class EventContextTests(unittest.TestCase):
    def setUp(self):
        self.actor = Principal('team', 'oncall', 'operator')
        self.doc = catalog(self.actor)[0]['fields']
        self.sample = event_sample(self.actor, self.doc, total=25, mixed=True)
        binding = ServiceBinding('team', ('oncall',), self.doc['service'], self.doc['environment'],
            self.doc['service_version'], observations={'alerts': dict(owner='oncall', source='test',
                url='http://127.0.0.1:1', authorization_env='READ')})
        self.model = Mock(side_effect=lambda *_: ScriptedModel(None))
        self.store = MemoryRunStore()
        self.service = WorkflowService('unused', store=self.store, config=TestConfig(api_key='offline-only'),
            incident_model_factory=self.model, max_concurrency=1, service_registry=ServiceRegistry([binding]))
        self.addCleanup(self.service.close)
        self.iid = deliver(self.service, self.actor, self.doc, self.sample)
        self.incident = self.service.get_incident(self.iid, self.actor)
        self.request = DiagnosisRequest(request_key='joint', execution_mode='live', model_budget=8, tool_budget=12).model_dump()
        self.read = self.enterContext(patch('providers.events.request_json', return_value=self.sample))

    def start(self):
        return self.service.start_diagnosis(self.iid, self.request, self.actor)

    def test_untrusted_claims_and_malformed_snapshots_do_not_start(self):
        bad = [dict(tenant_id='other'), dict(owner_id='other'), dict(source='other'), dict(service_version='v2'),
               dict(event_id=str(uuid4())), dict(event_revision=1), dict(ticket_reason='manual'), dict(peak_severity='critical'),
               dict(dispatch='running', incident_id=None, business_status=None), dict(omitted_count=0),
               dict(rule_counts=[]), dict(primary_alert_id=str(uuid4())), dict(last_signal_at=self.sample['first_signal_at'])]
        for values in bad:
            with self.subTest(values=values), self.assertRaises(IncidentError):
                self.read.return_value = dict(self.sample, **values)
                self.start()
        for values in [dict(alertname='Unknown'), dict(severity='low'), dict(message='arbitrary'),
                       dict(event_id=str(uuid4())), dict(alert_id=self.sample['primary_alert_id'])]:
            with self.subTest(values=values), self.assertRaises(IncidentError):
                self.read.return_value = deepcopy(self.sample)
                self.read.return_value['members'][1].update(values)
                self.start()
        self.read.reset_mock()
        with self.assertRaisesRegex(IncidentError, 'EVENT_SCOPE_DENIED'):
            self.service.start_diagnosis(self.iid, self.request, Principal('team', 'oncall'))
        self.read.assert_not_called()
        self.read.side_effect = ProviderError('NETWORK_ERROR', True)
        with self.assertRaisesRegex(IncidentError, 'EVENT_UPSTREAM_UNAVAILABLE'):
            self.start()
        self.model.assert_not_called()
        self.assertFalse(self.store.find_diagnosis(self.iid, 'joint', self.actor))

    @patch.dict('os.environ', OPSPILOT_REPAIRS_ENABLED='1')
    def test_same_key_freezes_once_preserves_counter_evidence_and_denies_write(self):
        barrier = Barrier(2)
        def concurrent(*args, **kwargs):
            barrier.wait(timeout=10)
            return self.sample
        self.read.side_effect = concurrent
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = list(pool.map(lambda _: self.start(), range(2)))
        self.assertEqual(first[0], second[0])
        self.assertNotEqual(first[1], second[1])
        self.read.side_effect = AssertionError('a replay must not fetch a new snapshot')
        self.assertEqual(self.start(), (first[0], True))
        self.assertEqual(self.read.call_args.kwargs['params']['incident_id'], self.iid)
        self.assertEqual(self.read.call_args.kwargs['bearer_env'], 'READ')
        self.service._executor.submit(lambda: None).result(timeout=30)
        row = self.store.get(first[0], self.actor)
        result, cfg = row['result'], row['config']
        snapshot = cfg['event_snapshot']
        self.assertEqual(digest(snapshot), cfg['run_spec']['event_snapshot_sha256'])
        self.assertEqual(result['event_snapshot'], snapshot)
        self.assertEqual((len(snapshot['members']), snapshot['omitted_count']), (20, 5))
        self.assertTrue(all(key not in json.dumps(snapshot) for key in ('fingerprint', 'owner_id', 'tenant_id')))
        self.assertEqual(self.model.call_count, 1)
        self.assertIn('EVENT_SIGNALS_ONLY', result['run_outcome']['investigation']['blockers'])
        self.assertFalse(result['manual_repair']['eligible'])
        self.assertFalse(result['repair_eligible'])
        self.assertIn('快照省略 5 条', result['final'])
        self.assertIn('超出本轮授权时间窗', result['final'])
        self.assertIn('反证引用', result['final'])
        signals = {row['evidence_id']: row['payload'] for row in result['evidence']}
        self.assertEqual({p['alert_id'] for p in signals.values()}, {m['alert_id'] for m in snapshot['members']})
        for p in signals.values():
            self.assertEqual((p['source_type'], p['event_id'], p['event_revision'], p['observed_at']),
                             ('event_member', snapshot['event_id'], snapshot['revision'], snapshot['observed_at']))
        [hypothesis] = result['output']['hypotheses']
        ref = EvidenceRef.model_validate_json(json.dumps(hypothesis['counter_refs'][0]))
        self.assertEqual(signals[ref.evidence_id]['status'], 'firing')
        stored = next(r for r in result['evidence'] if r['evidence_id'] == ref.evidence_id)
        item = Evidence.model_validate_json(json.dumps(stored))
        item.payload.update(tenant_id='hidden', owner_id='hidden', fingerprint='hidden')
        view = evidence_view(item)
        self.assertEqual(set(view['payload']), {
            'id', 'summary', 'source_type', 'event_id', 'event_revision', 'alert_id', 'alertname',
            'severity', 'status', 'starts_at', 'primary', 'observed_at'})
        self.assertEqual([opt['field_path'] for opt in view['reference_options']], ['summary'])
        statement = source_statement([ref], {ref.evidence_id: item})
        self.assertIn(f"事件 r{snapshot['revision']} 监控信号 {item.payload['alert_id']}", statement)
        self.assertIn(item.payload['summary'], statement)
        self.sample['revision'] += 1
        self.assertEqual(self.store.get(first[0])['result']['event_snapshot'], snapshot)
        with self.assertRaisesRegex(IncidentError, 'EVENT_REPAIR_BLOCKED'):
            self.store.repair_transaction(self.iid, self.actor, lambda *_: self.fail('repair attempted'))

    def test_snapshot_rechecks_revision_under_lock(self):
        def changing(*args, **kwargs):
            update = dict(self.doc, demo_case_id=None, symptoms='补充现象')
            self.store.patch_incident(self.iid, update, self.incident['revision'], self.actor)
            return self.sample
        self.read.side_effect = changing
        with self.assertRaisesRegex(IncidentError, 'EVENT_LINK_OR_REVISION_CHANGED'):
            self.start()
        self.model.assert_not_called()

    def test_manual_recovered_event_requires_follow_up(self):
        sample = event_sample(self.actor, self.doc, recovered=True)
        iid = deliver(self.service, self.actor, self.doc, sample)
        self.read.return_value = sample
        snapshot = freeze_event(self.service, self.actor, self.service.get_incident(iid, self.actor), None)
        scope = self.service.services.ticket(self.incident, self.actor).scope
        self.assertIn('监控已恢复', ' '.join(event_gaps(snapshot, scope)))
        self.assertEqual(EventSnapshot.model_validate(sample).active_count, 0)

    def test_nanosecond_beyond_window_is_reported(self):
        from datetime import datetime
        sample = deepcopy(self.sample)
        sample['last_signal_at'] = '2026-12-20T10:03:00.000000001Z'
        scope = SimpleNamespace(start=datetime.fromisoformat('2026-12-20T10:00:00Z'),
                                end=datetime.fromisoformat('2026-12-20T10:03:00Z'))
        self.assertIn('超出本轮授权时间窗', ' '.join(event_gaps(sample, scope)))

    def test_signal_and_scrape_failure_do_not_prove_mechanism(self):
        def obs(origin, **data):
            return SimpleNamespace(kind='observation', locator=origin+'/entry', payload=data)
        evidence = dict(a=obs('event_member', source_type='event_member'),
                        b=obs('get_service_metrics', metric='worker_up', value=0),
                        c=obs('get_service_logs', message='verified service observation'))
        claim = SimpleNamespace(level='mechanism', refs=[SimpleNamespace(evidence_id='a')])
        self.assertTrue(only_event_signals(claim, evidence))
        claim.refs.append(SimpleNamespace(evidence_id='b'))
        self.assertTrue(only_scrape_failure(claim, evidence))
        claim.refs.append(SimpleNamespace(evidence_id='c'))
        self.assertFalse(only_event_signals(claim, evidence))
        self.assertFalse(only_scrape_failure(claim, evidence))

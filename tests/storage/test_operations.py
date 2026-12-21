"""Run only against a dedicated, otherwise idle test database."""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import unittest
from runtime.context import RunContext, ExecutionError
from unittest.mock import patch
from uuid import uuid4

from psycopg.conninfo import conninfo_to_dict
from api.auth import Principal
from api.operations import Edit
from incidents.contracts import DiagnosisRequest
from incidents.support import IncidentError
from providers.bound import catalog
from providers.operations import edit, directory
from providers.registry import ServiceRegistry, ServiceBinding
from storage.runs import PostgresRunStore
from storage import queue
from tests.support import TestConfig
from workflow.service import WorkflowService
from workflow.queueing import DiagnosisQueue, Policy

DSN = os.getenv('INCIDENT_TEST_POSTGRES_DSN')


@unittest.skipUnless(DSN and conninfo_to_dict(DSN).get('dbname','').endswith('_test'), 'isolated PostgreSQL required')
class OperationsTests(unittest.TestCase):
    def setUp(self):
        self.p = Principal('queue_'+uuid4().hex,'alice','operator')
        self.other = Principal(self.p.tenant_id,'bob','operator')
        self.store = PostgresRunStore(DSN)
        self.doc = catalog(self.p)[0]['fields']
        self.req = DiagnosisRequest(request_key='one').model_dump()
        binding = ServiceBinding(self.p.tenant_id,('alice',),self.doc['service'],self.doc['environment'],
            self.doc['service_version'],observations={'alerts':dict(owner='alice',source='test',url='http://localhost',authorization_env='TEST')})
        self.svc = WorkflowService('unused',store=self.store,config=TestConfig(),service_registry=ServiceRegistry([binding]))
        self.svc.start()
        self.q = DiagnosisQueue(self.svc,2)
        self.svc.queue = self.q
        self.policy = Policy(tenant_id=self.p.tenant_id,owner='alice',service=binding.service,environment=binding.environment,
            rule='Down',severities=['high'],expires_at=datetime.now(timezone.utc)+timedelta(hours=1),
            daily_calls=8,cooldown_seconds=0,model_budget=8,tool_budget=12)
        self.q.policies[(self.p.tenant_id,'alice',binding.service,binding.environment,'Down')]=self.policy

    def tearDown(self):
        with self.store.pool.connection() as conn:
            for table in ('event_ticket_links','incidents','research_runs','service_edits','automation_pauses'):
                conn.execute('DELETE FROM '+table+' WHERE tenant_id=%s',(self.p.tenant_id,))
        self.svc.queue = None
        self.svc.close()

    def create(self, **changes):
        return self.store.create_incident(dict(self.doc,**changes),self.p)['id']

    def claim(self):
        with self.store.pool.connection() as conn:
            return queue.claim(conn,1,2)

    def test_duplicate_saturation_cancel_and_owner(self):
        iid=self.create()
        self.q.maximum=1
        with ThreadPoolExecutor(4) as pool:
            rows=list(pool.map(lambda _:self.q.submit(iid,self.p,self.req),range(4)))
        self.assertEqual(len({r['id'] for r in rows}),1)
        with self.assertRaisesRegex(IncidentError,'QUEUE_FULL'):
            self.q.submit(self.create(),self.p,self.req)
        with self.assertRaisesRegex(IncidentError,'REQUEST_KEY_REUSED'):
            self.q.submit(iid,self.p,dict(self.req,tool_budget=4))
        with self.assertRaises(IncidentError):
            self.q.cancel(rows[0]['id'],self.other)
        self.assertEqual(self.q.cancel(rows[0]['id'],self.p)['state'],'cancelled')
        self.assertIsNone(self.claim())

    def test_full_queue_preserves_rejection_reason_and_manual_error(self):
        self.q.maximum = self.q.max_auto_pending = 1

        def automatic(rule):
            iid = self.create(reported_severity='high')
            with self.store.pool.connection() as conn:
                self.q.automatic(conn, iid, self.p, dict(self.doc, reported_severity='high'), rule)
            return next(job for job in self.q.list(self.p) if job['incident_id'] == iid)

        self.assertEqual(automatic('Down')['state'], 'waiting')
        for rule, reason in [('Down', 'QUEUE_FULL'), ('Other', 'NOT_AUTHORIZED')]:
            job = automatic(rule)
            self.assertEqual((job['state'], job['reason'], job['reserved']), ('skipped', reason, 0))
        with self.assertRaisesRegex(IncidentError, 'QUEUE_FULL') as error:
            self.q.submit(self.create(), self.p, self.req)
        self.assertEqual(error.exception.status, 429)

    def test_claim_race_service_cap_and_recovery(self):
        for name,priority in [('same','low'),('same','critical'),('other','high')]:
            self.q.submit(self.create(service=name,reported_severity=priority),self.p,self.req)
        with ThreadPoolExecutor(4) as pool:
            claims=[r for r in pool.map(lambda _:self.claim(),range(4)) if r]
        self.assertEqual({r['priority'] for r in claims},{3,4})
        job=claims[0]
        with self.store.pool.connection() as conn:
            conn.execute("UPDATE diagnosis_queue SET expires_at=now()-interval '1 minute' WHERE id=%s",(job['id'],))
        other=self.claim()
        self.assertEqual(other['id'],job['id'])
        self.assertNotEqual(other['lease'],job['lease'])
        with self.assertRaisesRegex(IncidentError,'LEASE_LOST'):
            self.store.begin_diagnosis(job['incident_id'],str(uuid4()),job['execution'],self.p,dict(queue_claim=job))

    def test_revision_is_rechecked(self):
        iid=self.create()
        self.q.submit(iid,self.p,self.req)
        self.store.patch_incident(iid,self.doc,1,self.p)
        self.q.tick()
        self.assertEqual(self.q.list(self.p)[0]['reason'],'REVISION_CHANGED')

    def test_service_auto_cap_includes_leases_but_excludes_manual_and_other_services(self):
        self.q.max_auto_pending = 1
        key = next(iter(self.q.policies))
        self.q.policies[key] = self.policy.model_copy(update={'daily_calls': 80})
        def submit(_):
            doc = dict(self.doc, reported_severity='high')
            iid = self.create(reported_severity='high')
            with self.store.pool.connection() as conn:
                self.q.automatic(conn, iid, self.p, doc, 'Down')
            return iid
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(submit, range(4)))
        jobs = self.q.list(self.p)
        self.assertEqual(sum(j['state'] == 'waiting' for j in jobs), 1)
        self.assertEqual(sum(j['reason'] == 'SERVICE_AUTO_QUEUE_FULL' for j in jobs), 3)
        self.assertEqual(sum(j['reserved'] for j in jobs), 8)
        self.assertEqual(self.claim()['state'], 'leased')
        skipped = submit(0)
        self.assertEqual(next(j['reason'] for j in self.q.list(self.p) if j['incident_id'] == skipped),
                         'SERVICE_AUTO_QUEUE_FULL')
        manual = self.q.submit(self.create(), self.p, self.req)
        self.assertEqual(manual['state'], 'waiting')
        doc = dict(self.doc, service='other', reported_severity='high')
        iid = self.create(service='other', reported_severity='high')
        self.q.policies[(self.p.tenant_id, 'alice', 'other', doc['environment'], 'Down')] = (
            self.policy.model_copy(update={'service': 'other'}))
        with self.store.pool.connection() as conn:
            self.q.automatic(conn, iid, self.p, doc, 'Down')
        self.assertEqual(next(j['state'] for j in self.q.list(self.p) if j['incident_id'] == iid), 'waiting')

    def linked(self, **options):
        from tests.event_support import deliver, event_sample
        self.q.policies[next(iter(self.q.policies))] = self.policy.model_copy(update={'allow_events': True})
        sample = event_sample(self.p, self.doc, **options)
        iid = deliver(self.svc, self.p, self.doc, sample)
        self.assertEqual(deliver(self.svc, self.p, self.doc, sample), iid)
        job = next(j for j in self.q.list(self.p) if j['incident_id'] == iid)
        self.assertEqual((job['event_id'], job['state'], job['reserved']), (sample['event_id'], 'waiting', 8))
        return sample

    def test_event_auto_skip_checks_all_members_and_policy(self):
        with patch('providers.events.request_json') as control, patch.object(self.svc._executor, 'submit') as start:
            for reason, options in [('EVENT_RECOVERED', {'recovered': True}),
                                    ('EVENT_NOT_AUTHORIZED', {'mixed': True}),
                                    ('EVENT_NOT_AUTHORIZED', {'total': 25}),
                                    ('AUTHORIZATION_CHANGED', {})]:
                with self.subTest(reason=reason, options=options):
                    sample = self.linked(**options)
                    control.return_value = sample
                    if options.get('total'):
                        # A hidden or previously escalated member cannot inherit the visible authorization.
                        sample['rule_counts'][0]['severities'].append('critical')
                        sample['peak_severity'] = 'critical'
                    if reason == 'AUTHORIZATION_CHANGED':
                        self.q.policies[next(iter(self.q.policies))] = self.policy
                    self.assertFalse(self.q.tick())
                    job = next(j for j in self.q.list(self.p) if j['incident_id'] == sample['incident_id'])
                    self.assertEqual((job['reason'], job['state'], job['reserved'], job['run_id']),
                                     (reason, 'skipped', 0, None))
            self.assertEqual(control.call_count, 3)
            start.assert_not_called()

    def test_event_daily_budget_consumed_once_while_waiting(self):
        from tests.event_support import deliver, event_sample
        self.linked()
        sample = event_sample(self.p, self.doc)
        iid = deliver(self.svc, self.p, self.doc, sample)
        rows = self.q.list(self.p)
        self.assertEqual(len(rows), 2)
        rejected = next(job for job in rows if job['incident_id'] == iid)
        self.assertEqual((rejected['reason'], rejected['state'], rejected['reserved']), ('DAILY_BUDGET', 'skipped', 0))
        self.assertEqual(sum(job['reserved'] for job in rows), 8)

    def test_event_unknown_receipt_and_timeout_release_reservation(self):
        from providers.errors import ProviderError
        sample = self.linked()
        errors = [ProviderError('EVENT_REVISION_CONFLICT')] + [ProviderError('NETWORK_ERROR', True)]*5
        with patch('providers.events.request_json', side_effect=errors), patch.object(self.svc._executor, 'submit') as start:
            for attempt in range(1, 7):
                self.assertFalse(self.q.tick())
                [job] = self.q.list(self.p)
                self.assertEqual(job['attempts'], attempt)
                self.assertEqual(job['reason'], 'DELIVERY_NOT_CONFIRMED' if attempt == 1 else 'EVENT_UPSTREAM_UNAVAILABLE')
                self.assertEqual((job['state'], job['reserved']), ('waiting', 8) if attempt < 6 else ('skipped', 0))
            start.assert_not_called()
        self.assertIsNone(self.claim())
        manual = self.q.submit(sample['incident_id'], self.p, self.req)
        with patch('providers.events.request_json', return_value=dict(sample, source='another')):
            self.assertFalse(self.q.tick())
        row = next(j for j in self.q.list(self.p) if j['id'] == manual['id'])
        self.assertEqual((row['state'], row['reason'], row['run_id']), ('failed', 'EVENT_SCOPE_DENIED', None))

    def test_event_automatic_checkpoint_reuses_snapshot_budget_and_receipt(self):
        from copy import deepcopy
        from storage.recovery import RecoveryInterrupted
        from tests.event_support import deliver
        from workflow.recovery import execute, execution_request
        from agents.simulation import ScriptedModel
        self.store.setup_checkpoints()
        self.svc.checkpoint_recovery = True
        self.svc._base_config = TestConfig(api_key='offline-only')
        self.svc._incident.model_factory = lambda *_: model
        model = ScriptedModel(None)
        sample = self.linked(total=25)
        iid = sample['incident_id']

        def interrupt(point, journal):
            if point == 'after_response_saved':
                raise RecoveryInterrupted('simulate process loss after durable response')

        # Drive one worker synchronously. A second service must never own this database.
        with patch.object(model, 'invoke', wraps=model.invoke) as calls, \
                patch('providers.events.request_json', return_value=sample) as control:
            with patch.object(self.store, '_recovery_fault', interrupt, create=True), \
                    patch.object(self.svc._executor, 'submit', side_effect=lambda job, *args: job(*args)):
                self.assertTrue(self.q.tick())
            [job] = self.q.list(self.p)
            self.assertEqual((job['state'], job['reserved'], calls.call_count), ('running', 8, 1))
            rid = job['run_id']
            self.addCleanup(self.clear_event_checkpoints, rid)
            row = self.store.get(rid)
            self.assertEqual(row['status'], 'running')
            self.assertEqual(row['config']['incident_snapshot']['event_id'], sample['event_id'])
            snapshot = deepcopy(row['config']['event_snapshot'])
            sample['revision'] += 1
            control.side_effect = AssertionError('a checkpoint replay cannot read fresh members')
            request = execution_request(row, self.svc)
            tampered = dict(request, event_snapshot=dict(snapshot, revision=0))
            self.assertEqual(self.svc._incident.resume_error(tampered), 'EVENT_SNAPSHOT_MISMATCH')
            result = execute(self.svc, rid, request)
            self.assertEqual(result['event_snapshot'], snapshot)
            self.assertEqual(result['recovery']['recoveries'], 1)
            self.assertEqual(result['run_summary']['model_calls'], calls.call_count)
            self.assertGreater(calls.call_count, 1)
            self.assertLessEqual(calls.call_count, 8)
            self.assertIn('快照省略 5 条', result['final'])
            self.assertEqual(len(result['evidence']), 20)
            self.assertEqual(self.svc.start_diagnosis(iid, job['execution'], self.p), (rid, True))
            self.assertEqual(deliver(self.svc, self.p, self.doc, sample), iid)
            self.assertIsNone(self.claim())
            self.assertEqual(control.call_count, 1)
            [done] = self.q.list(self.p)
            self.assertEqual((done['attempts'], done['run_id']), (1, rid))
            with self.store.pool.connection() as conn:
                rows = conn.execute("SELECT status FROM run_operations WHERE run_id=%s AND kind='model'", (rid,)).fetchall()
                self.assertEqual(len(rows), calls.call_count)
                self.assertTrue(all(r['status'] == 'responded' for r in rows))
            with self.assertRaisesRegex(IncidentError, 'EVENT_REPAIR_BLOCKED'):
                self.store.repair_transaction(iid, self.p, lambda *_: self.fail('repair attempted'))

    @staticmethod
    def clear_event_checkpoints(rid):
        from psycopg import connect
        with connect(DSN) as conn:
            for table in ('checkpoint_writes', 'checkpoint_blobs', 'checkpoints'):
                conn.execute(f'DELETE FROM {table} WHERE thread_id=%s', (rid,))

    def test_linked_delivery_never_inherits_single_alert_permission(self):
        self.svc.bridge_routes = (('LOCAL_BRIDGE', dict(tenant_id=self.p.tenant_id, owner='alice', source='test',
            service=self.doc['service'], environment=self.doc['environment'], rules=['Down'])),)
        iid = str(uuid4())
        ref = dict(event_id=str(uuid4()), event_revision=2, ticket_reason='threshold')
        document = dict(self.doc, reported_severity='high', demo_case_id=None)

        def deliver(_):
            return self.svc.put_alert_incident(iid, document, 'e'*64, self.p, 'Down', ref)

        with patch('storage.queue.record_initial_skip', side_effect=RuntimeError('rollback')):
            with self.assertRaisesRegex(RuntimeError, 'rollback'):
                deliver(0)
        self.assertIsNone(self.store.event_link(iid, self.p))
        self.assertIsNone(self.store.get_incident(iid, self.p))
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(list(pool.map(deliver, range(8))), [iid]*8)
        [job] = self.q.list(self.p)
        self.assertEqual((job['state'], job['reason'], job['reserved']), ('skipped', 'NOT_AUTHORIZED', 0))
        self.assertEqual(self.store.event_link(iid, self.p)['event_id'], ref['event_id'])
        self.assertIsNone(self.claim())

    def test_initial_skip_is_atomic_idempotent_and_does_not_lock_budget(self):
        iid = str(uuid4())
        doc = dict(self.doc, reported_severity='high')
        with patch('storage.queue.lock', side_effect=AssertionError('unnecessary lock')):
            for _ in range(2):
                self.svc.put_alert_incident(iid, doc, 'a'*64, self.p, 'Unregistered')
        rows = self.q.list(self.p)
        self.assertEqual(len(rows), 1)
        self.assertEqual(tuple(rows[0][k] for k in ('state','reason','reserved','revision')),
                         ('skipped','NOT_AUTHORIZED',0,1))
        failed_id = str(uuid4())
        with patch('storage.queue.record_initial_skip', side_effect=RuntimeError('rollback')):
            with self.assertRaisesRegex(RuntimeError, 'rollback'):
                self.svc.put_alert_incident(failed_id, doc, 'b'*64, self.p, 'Unregistered')
        self.assertIsNone(self.store.get_incident(failed_id, self.p))

    def test_admission_cancel_and_replay(self):
        iid=self.create()
        job=self.q.submit(iid,self.p,self.req)
        claimed=self.claim()
        rid=str(uuid4())
        self.store.begin_diagnosis(iid,rid,self.req,self.p,dict(queue_claim=claimed))
        self.assertEqual(self.q.submit(iid,self.p,self.req)['run_id'],rid)
        context=RunContext(rid)
        context.cancelled=lambda:self.q.cancelled(rid)
        context.reserve('tool')
        self.assertTrue(self.q.cancel(job['id'],self.p)['cancel_requested'])
        with self.assertRaises(ExecutionError) as error:
            context.reserve('model')
        self.assertEqual(error.exception.code,'CANCELLED')
        self.assertEqual(context.counts['model_calls'],0)
        self.store.finish(rid,{'status':'failed','run_summary':{'termination_reason':'CANCELLED'}})
        self.assertIsNone(self.claim())
        self.assertEqual(self.q.list(self.p)[0]['state'],'cancelled')
        self.assertEqual(self.store.events(rid)[-1]['type'],'final')

    def test_pause_after_claim_is_checked_again(self):
        iid=self.create(reported_severity='high')
        with self.store.pool.connection() as conn:
            self.q.automatic(conn,iid,self.p,dict(self.doc,reported_severity='high'),'Down')
        claimed=self.claim()
        self.q.pause(self.p,self.doc['service'],self.doc['environment'],True)
        with self.assertRaisesRegex(IncidentError,'AUTOMATION_PAUSED'):
            self.store.begin_diagnosis(iid,str(uuid4()),claimed['execution'],self.p,dict(queue_claim=claimed))
        self.assertIsNone(self.store.get_incident(iid,self.p)['latest_run_id'])

    def test_clock_regression_does_not_enable_a_zero_cooldown(self):
        def reserve():
            iid = self.create(reported_severity='high')
            with self.store.pool.connection() as conn:
                self.q.automatic(conn, iid, self.p, dict(self.doc, reported_severity='high'), 'Down')
            return next(job for job in self.q.list(self.p) if job['incident_id'] == iid)

        first = reserve()
        self.assertEqual(first['reserved'], 8)
        with self.store.pool.connection() as conn:
            conn.execute("""UPDATE diagnosis_queue SET created_at=clock_timestamp()+interval '1 minute'
                            WHERE id=%s""", (first['id'],))
        second = reserve()
        self.assertEqual((second['reason'], second['reserved']), ('DAILY_BUDGET', 0))
        self.q.policies[next(iter(self.q.policies))] = self.policy.model_copy(update={'cooldown_seconds': 30})
        third = reserve()
        self.assertEqual((third['reason'], third['reserved']), ('COOLDOWN', 0))

    def test_daily_reservation_recovery_pause_and_expiry(self):
        def automatic(_):
            doc=dict(self.doc,reported_severity='high')
            iid=self.create(reported_severity='high')
            with self.store.pool.connection() as conn:
                self.q.automatic(conn,iid,self.p,doc,'Down')
            return iid
        def lookup(iid):
            return next(j for j in self.q.list(self.p) if j['incident_id']==iid)
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(automatic,range(3)))
        items=self.q.list(self.p)
        self.assertEqual(sum(j['reserved'] for j in items),8)
        self.assertEqual(sum(j['reason']=='DAILY_BUDGET' for j in items),2)
        self.q.cancel(next(j['id'] for j in items if j['reserved']),self.p)
        recovered=automatic(1)
        self.assertEqual(lookup(recovered)['reserved'],8)
        with patch('workflow.queueing.request_json',return_value={'items':[dict(name='Down',severity='high',status='resolved')]}):
            self.q.tick()
        self.assertEqual(lookup(recovered)['reason'],'ALERT_RECOVERED')
        self.q.pause(self.p,self.doc['service'],self.doc['environment'],True)
        self.assertEqual(lookup(automatic(1))['reason'],'AUTOMATION_PAUSED')
        self.q.policies[next(iter(self.q.policies))]=self.policy.model_copy(update={'expires_at':datetime.now(timezone.utc)})
        self.assertEqual(lookup(automatic(1))['reason'],'AUTHORIZATION_EXPIRED')

    def test_bad_alert_receipt_cannot_start_or_block_other_jobs_forever(self):
        iid = self.create(reported_severity='high')
        with self.store.pool.connection() as conn:
            self.q.automatic(conn, iid, self.p, dict(self.doc, reported_severity='high'), 'Down')
        malformed = [None, [], {'items': None}, {'items': [None]}, {'items': [dict(name='Down', severity='high')]}, []]
        with patch('workflow.queueing.request_json', side_effect=malformed):
            for _ in range(6):
                self.assertFalse(self.q.tick())
        job = self.q.list(self.p)[0]
        self.assertEqual((job['state'], job['reason'], job['reserved']), ('skipped', 'PROVIDER_FORMAT_INVALID', 0))
        self.assertIsNone(self.store.get_incident(iid, self.p)['latest_run_id'])

    def test_register_disable_reactivate_and_revision_conflict(self):
        new=Edit(service='other',environment='staging',version='v1',enabled=True,revision=None)
        edit(self.svc,self.p,new)
        with self.assertRaises(IncidentError):
            edit(self.svc,self.other,new)
        disabled = new.model_copy(update={'revision':1,'enabled':False})
        edit(self.svc,self.p,disabled)
        with self.assertRaises(IncidentError):
            edit(self.svc,self.p,disabled)
        self.assertNotIn('other',[b['service'] for b in self.svc.services.catalog(self.p)])
        edit(self.svc,self.p,new.model_copy(update={'revision':2,'version':'v2'}))
        self.assertEqual(next(s for s in directory(self.svc,self.p) if s['service']=='other')['version'],'v2')

"""V1.1 工单、旧回执与 V1.2 关联表。仅在一次性测试库中执行 DDL。"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from api.auth import Principal
from api.control_bridge import AlertIncident
from incidents.support import IncidentError
from storage import runs


DSN = os.getenv('INCIDENT_TEST_POSTGRES_DSN')
FIXTURES = Path(__file__).resolve().parents[2] / 'fixtures/v12'
INPUTS = json.loads((FIXTURES / 'inputs.json').read_text(encoding='utf-8'))
EXPECTED = json.loads((FIXTURES / 'expected.json').read_text(encoding='utf-8'))
CONTRACTS = json.loads((FIXTURES / 'contracts.json').read_text(encoding='utf-8'))
OWNER = Principal(INPUTS['route']['tenant_id'], INPUTS['route']['owner_id'])


def legacy_payload(row):
    return AlertIncident.model_validate({**CONTRACTS['legacy']['request'], 'fingerprint': row['fingerprint']})


class DeliveryContractTests(unittest.TestCase):
    def test_v11_canonical_bytes_and_digests(self):
        sample = CONTRACTS['legacy']
        payload = AlertIncident.model_validate(sample['request'])
        self.assertEqual(payload.model_dump(), sample['request'])
        canonical = json.dumps(payload.model_dump(), ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        self.assertEqual(canonical.encode(), sample['canonical'].encode())
        self.assertEqual(payload.delivery_digest(), sample['delivery_digest'])
        for row in INPUTS['legacy']:
            self.assertEqual(legacy_payload(row).delivery_digest(), row['delivery_digest'])


@unittest.skipUnless(DSN and conninfo_to_dict(DSN).get('dbname', '').endswith('_test'),
                     'requires isolated *_test PostgreSQL')
class EventMigrationTests(unittest.TestCase):
    def setUp(self):
        admin = self.enterContext(psycopg.connect(DSN, autocommit=True))
        name = 'migration_' + uuid4().hex + '_test'
        admin.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
        self.addCleanup(admin.execute, sql.SQL('DROP DATABASE {}').format(sql.Identifier(name)))
        self.dsn = make_conninfo(DSN, dbname=name)
        self.db = self.enterContext(psycopg.connect(self.dsn, autocommit=True))

    def open_store(self):
        store = runs.PostgresRunStore(self.dsn)
        self.addCleanup(store.close)
        return store

    def versions(self):
        return [row[0] for row in self.db.execute('SELECT version FROM incident_schema_versions ORDER BY version')]

    def test_v5_failure_rollback_retry_and_lost_receipt(self):
        with patch.object(runs, 'MIGRATIONS', runs.MIGRATIONS[:5]):
            old = self.open_store()
        self.assertEqual(self.versions(), [1, 2, 3, 4, 5])
        for row in INPUTS['legacy']:
            if row['state'] == 'pending':
                continue
            # The running job committed in Python but Go never received its ID.
            old.put_alert_incident(row['id'], legacy_payload(row).incident_document(), row['delivery_digest'],
                                   OWNER, version_matches=True)
            if row['business_status'] == 'resolved':
                self.db.execute("UPDATE incidents SET business_status='resolved', revision=%s WHERE id=%s",
                                (row['revision'], row['id']))
        old.close()
        before = self.db.execute('SELECT * FROM incidents ORDER BY id').fetchall()
        indexes = "SELECT indexdef FROM pg_indexes WHERE tablename='incidents' ORDER BY indexname"
        before_indexes = self.db.execute(indexes).fetchall()
        self.db.execute('CREATE TABLE event_ticket_links(conflict int)')
        with self.assertRaises(psycopg.errors.DuplicateTable):
            self.open_store()
        self.assertEqual(self.versions(), [1, 2, 3, 4, 5])
        self.assertIsNone(self.db.execute("SELECT to_regprocedure('check_event_ticket_scope()')").fetchone()[0])
        self.db.execute('DROP TABLE event_ticket_links')
        self.open_store().close()
        store = self.open_store()
        self.assertEqual(self.versions(), [1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(self.db.execute('SELECT * FROM incidents ORDER BY id').fetchall(), before)
        self.assertEqual(self.db.execute(indexes).fetchall(), before_indexes)
        for row in INPUTS['legacy']:
            payload = legacy_payload(row)
            for _ in range(2):
                self.assertEqual(store.put_alert_incident(row['id'], payload.incident_document(),
                                                         payload.delivery_digest(), OWNER, version_matches=True),
                                 row['id'])
            current = store.get_incident(row['id'], OWNER)
            self.assertEqual(current['revision'], row['revision'] or 1)
            self.assertEqual(current['business_status'], row['business_status'] or 'open')
        sample = CONTRACTS['legacy']
        with self.assertRaisesRegex(IncidentError, 'ALERT_INCIDENT_DELIVERY_CONFLICT'):
            store.put_alert_incident(sample['incident_id'], {}, 'f' * 64, OWNER, version_matches=True)
        with self.db.cursor(row_factory=psycopg.rows.dict_row) as cursor:
            rows = cursor.execute("""SELECT i.id AS incident_id, count(*) AS count, business_status,
                       revision, event_id FROM incidents i LEFT JOIN event_ticket_links l ON l.incident_id=i.id
                       GROUP BY i.id, event_id ORDER BY i.id""").fetchall()
        self.assertEqual(rows, EXPECTED['legacy'])
        digests = self.db.execute('SELECT id,alert_delivery_digest FROM incidents ORDER BY id').fetchall()
        self.assertEqual(digests, [(r['id'], r['delivery_digest']) for r in INPUTS['legacy']])

    def test_event_retry_concurrency_and_atomic_link(self):
        first, second = self.open_store(), self.open_store()
        sample = CONTRACTS['event']
        iid = sample['incident_id']
        payload = AlertIncident.model_validate(sample['request'])
        doc = payload.incident_document()
        ref = dict(payload.reference(), source=INPUTS['route']['source'])

        def deliver(n, target=iid, callback=None):
            return (first, second)[n % 2].put_alert_incident(target, doc, payload.delivery_digest(), OWNER,
                version_matches=True, event=ref, on_created=callback)

        def fail(conn, revision):
            self.assertEqual(revision, 1)
            self.assertEqual(conn.execute('SELECT count(*) AS n FROM event_ticket_links').fetchone()['n'], 1)
            raise RuntimeError('injected')

        with self.assertRaisesRegex(RuntimeError, 'injected'):
            deliver(0, callback=fail)
        self.assertIsNone(first.get_incident(iid, OWNER))
        with ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(list(pool.map(deliver, range(16))), [iid] * 16)
        self.assertEqual(first.event_link(iid, OWNER)['event_id'], ref['event_id'])
        self.assertIsNone(first.event_link(iid, Principal('other', OWNER.user_id)))
        with self.assertRaisesRegex(IncidentError, 'ALERT_INCIDENT_DELIVERY_CONFLICT'):
            deliver(0, target=str(uuid4()))
        self.assertEqual(len(first.list_incidents(OWNER)), 1)
        for change in (dict(service='other'), dict(service_version='v2'), dict(environment='production')):
            with self.assertRaisesRegex(IncidentError, 'EVENT_SCOPE_IMMUTABLE'):
                first.patch_incident(iid, dict(doc, **change), 1, OWNER)
            with self.assertRaises(psycopg.errors.CheckViolation):
                self.db.execute('UPDATE incidents SET document=document || %s::jsonb WHERE id=%s', (json.dumps(change), iid))
        edited = first.patch_incident(iid, dict(doc, title='复核中'), 1, OWNER)
        self.assertEqual(deliver(1), iid)
        self.assertEqual(first.get_incident(iid, OWNER), edited)
        self.assertEqual(first.list_incidents(OWNER), [edited])
        self.assertEqual(edited['revision'], 2)

    def test_v6_with_scope_drift_refuses_silent_upgrade(self):
        with patch.object(runs, 'MIGRATIONS', runs.MIGRATIONS[:6]):
            store = self.open_store()
            payload = AlertIncident.model_validate(CONTRACTS['event']['request'])
            iid = store.put_alert_incident(str(uuid4()), payload.incident_document(), payload.delivery_digest(), OWNER,
                version_matches=True, event=dict(payload.reference(), source=INPUTS['route']['source']))
            store.close()
        sql_update = "UPDATE incidents SET document=jsonb_set(document,'{service_version}',to_jsonb(%s::text)) WHERE id=%s"
        self.db.execute(sql_update, ('drift', iid))
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.open_store()
        self.assertEqual(self.versions(), list(range(1, 7)))
        self.db.execute(sql_update, (payload.service_version, iid))
        self.open_store()
        self.assertEqual(self.versions(), list(range(1, 8)))

    def test_empty_restart_constraints_and_future_version(self):
        self.open_store().close()
        store = self.open_store()
        self.assertEqual(self.versions(), [1, 2, 3, 4, 5, 6, 7])
        event = CONTRACTS['event']['request']
        document = legacy_payload(INPUTS['legacy'][0]).incident_document()
        first, second = [store.create_incident(document, OWNER)['id'] for _ in range(2)]
        other = Principal('other', OWNER.user_id)
        third = store.create_incident(document, other)['id']
        rotated = store.create_incident({**document, 'service_version': 'v2'}, OWNER)['id']

        def link(iid, event_id=event['event_id'], owner=OWNER):
            self.db.execute("""INSERT INTO event_ticket_links
                (incident_id,tenant_id,user_id,source,service,environment,service_version,
                 event_id,event_revision,ticket_reason) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (iid, owner.tenant_id, owner.user_id, INPUTS['route']['source'], event['service'],
                 event['environment'], event['service_version'], event_id, event['event_revision'],
                 event['ticket_reason']))

        link(first)
        with self.assertRaises(psycopg.errors.UniqueViolation):
            link(second)
        with self.assertRaises(psycopg.errors.UniqueViolation):
            link(first, uuid4())
        for iid in (third, rotated):
            with self.assertRaises(psycopg.errors.CheckViolation):
                link(iid, uuid4())
        link(third, owner=other)
        store.close()
        self.db.execute('INSERT INTO incident_schema_versions(version) VALUES (8)')
        with self.assertRaisesRegex(RuntimeError, '不支持的工单库版本'):
            self.open_store()
        self.db.execute('DELETE FROM incident_schema_versions WHERE version IN (5,8)')
        with self.assertRaisesRegex(RuntimeError, '不支持的工单库版本'):
            self.open_store()

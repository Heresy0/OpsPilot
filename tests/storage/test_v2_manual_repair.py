"""Isolated PostgreSQL persistence/claim checks; fixed model and platform responses."""
import os
import unittest

from psycopg.conninfo import conninfo_to_dict
from storage.runs import PostgresRunStore
from tests.workflow import test_v2_manual_repair as controls


DSN = os.getenv('INCIDENT_TEST_POSTGRES_DSN')


@unittest.skipUnless(DSN, 'requires isolated *_test PostgreSQL')
class PostgresManualRepairTests(unittest.TestCase):
    setUp = controls.V2ManualRepairTests.setUp
    registry = controls.V2ManualRepairTests.registry
    platform = controls.V2ManualRepairTests.platform
    diagnose = controls.V2ManualRepairTests.diagnose
    propose = controls.V2ManualRepairTests.propose
    approve = controls.V2ManualRepairTests.approve
    execute = controls.V2ManualRepairTests.execute

    def make_store(self):
        if not conninfo_to_dict(DSN).get('dbname', '').endswith('_test'):
            raise RuntimeError('Repair tests require an isolated *_test database')
        return PostgresRunStore(DSN)

    def tearDown(self):
        with self.service._store.pool.connection() as conn:
            ids = [row['run_id'] for row in conn.execute(
                'SELECT run_id FROM research_runs WHERE tenant_id=%s', (self.owner.tenant_id,)).fetchall()]
            for table in ('checkpoint_writes', 'checkpoint_blobs', 'checkpoints'):
                if conn.execute('SELECT to_regclass(%s) AS name', (table,)).fetchone()['name']:
                    for run_id in ids:
                        conn.execute(f'DELETE FROM {table} WHERE thread_id=%s', (run_id,))
            for table in ('confirmed_incident_cases', 'incidents', 'research_runs'):
                conn.execute(f'DELETE FROM {table} WHERE tenant_id=%s', (self.owner.tenant_id,))
        self.client.close()
        self.service.close()

    test_disabled_manual_resolution = controls.V2ManualRepairTests.test_default_off_keeps_recommendations_and_manual_resolution
    test_disabled_approved_plan = controls.V2ManualRepairTests.test_disabled_blocks_all_mutations_including_an_approved_plan
    test_full_api_flow_and_replay = controls.V2ManualRepairTests.test_api_diagnosis_manual_approval_execution_verification_and_replay
    test_concurrent_claim = controls.V2ManualRepairTests.test_concurrent_execution_claims_only_one_external_write
    test_binding_drift = controls.V2ManualRepairTests.test_binding_change_between_diagnosis_and_proposal_is_denied
    test_configuration_drift_after_approval = controls.V2ManualRepairTests.test_configuration_change_after_approval_prevents_write
    test_other_owner = controls.V2ManualRepairTests.test_other_user_cannot_read_or_execute_plan
    test_unknown_receipt = controls.V2ManualRepairTests.test_unknown_write_receipt_is_not_automatically_repeated
    test_unknown_baseline = controls.V2ManualRepairTests.test_unknown_or_healthy_baseline_never_writes
    test_partial_baseline = controls.V2ManualRepairTests.test_one_abnormal_and_one_unknown_check_blocks_repair
    test_registration_changed_in_flight = controls.V2ManualRepairTests.test_registration_change_during_preflight_blocks_execution

    def test_proposal_survives_store_reopen_and_requires_new_explicit_execution(self):
        self.diagnose()
        plan = self.propose()
        old = self.service._store
        self.service._store = PostgresRunStore(DSN)
        old.close()
        restored = self.service.repairs.get(self.incident['id'], plan['id'], self.owner)
        self.assertEqual(restored['digest'], plan['digest'])
        self.assertEqual(restored['source_authorization'], plan['source_authorization'])
        self.assertEqual(self.writes, 0)
        self.approve(restored)
        self.assertEqual(self.execute(restored).json()['status'], 'verified')
        self.assertEqual(self.writes, 1)

    def test_interrupted_claim_is_not_replayed_as_an_external_write(self):
        self.diagnose()
        plan = self.approve(self.propose())
        def interrupted(incident, plans):
            plans[0].update(status='executing', execution_key='interrupted')
        self.service._store.repair_transaction(self.incident['id'], self.owner, interrupted)
        self.service._store.recover_repairs()
        response = self.execute(plan, 'interrupted')
        self.assertEqual(response.json()['status'], 'manual_required', response.text)
        self.assertEqual(self.writes, 0)

    def test_checkpointed_report_can_authorize_a_separate_manual_proposal(self):
        self.store.setup_checkpoints()
        self.service.checkpoint_recovery = True
        result = self.diagnose()
        self.assertEqual(result['recovery']['mode'], 'postgres_v1')
        self.assertEqual(self.store.get(self.run_id)['config']['run_spec']['recovery']['mode'], 'postgres_v1')
        plan = self.approve(self.propose())
        self.assertEqual(self.execute(plan).json()['status'], 'verified')
        self.assertEqual(self.writes, 1)

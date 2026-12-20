"""使用工单行锁串行更新修复状态，保护并发的业务修改。"""
from copy import deepcopy
from psycopg.types.json import Jsonb
from incidents.support import IncidentError, now
from storage.incidents import public_incident


def guard_active(plans):
    if any(plan['status'] == 'executing' for plan in plans):
        raise IncidentError('REPAIR_IN_PROGRESS')


class PostgresRepairs:
    def worker_rule_requires_review(self, target_digest):
        with self.pool.connection() as conn:
            return conn.execute("""SELECT 1 FROM incident_repairs r JOIN incidents i ON i.id=r.incident_id
                WHERE i.business_status != 'resolved' AND EXISTS (
                    SELECT 1 FROM jsonb_array_elements(r.document) AS entry(plan)
                    WHERE plan->>'status' IN ('executing','manual_required')
                      AND plan #>> '{rule_source,target_digest}' = %s
                ) LIMIT 1""", (target_digest,)).fetchone() is not None

    def get_repairs(self, iid, principal):
        with self.pool.connection() as conn:
            row = conn.execute('SELECT r.document FROM incidents i LEFT JOIN incident_repairs r ON r.incident_id=i.id '
                'WHERE i.id=%s AND i.tenant_id=%s AND i.user_id=%s', (iid, principal.tenant_id, principal.user_id)).fetchone()
        if row is None:
            raise IncidentError('INCIDENT_NOT_FOUND', 404)
        return deepcopy(row['document'] or [])

    def repair_transaction(self, iid, principal, mutation):
        with self.pool.connection() as conn:
            row = self._incident_lock(conn, iid, principal, allow_repair=True)
            if self._link(conn, iid, principal):
                raise IncidentError('EVENT_REPAIR_BLOCKED', 403)
            record = conn.execute('SELECT document FROM incident_repairs WHERE incident_id=%s', (iid,)).fetchone()
            plans = record['document'] if record else []
            result = mutation(public_incident(row), plans)
            conn.execute('INSERT INTO incident_repairs(incident_id,document) VALUES(%s,%s) '
                         'ON CONFLICT(incident_id) DO UPDATE SET document=EXCLUDED.document', (iid, Jsonb(plans)))
            return deepcopy(result)

    def _guard_repair(self, conn, iid):
        record = conn.execute('SELECT document FROM incident_repairs WHERE incident_id=%s', (iid,)).fetchone()
        guard_active(record['document'] if record else [])

    def recover_repairs(self):
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT * FROM incident_repairs WHERE document @> '[{\"status\":\"executing\"}]'::jsonb FOR UPDATE").fetchall()
            for row in rows:
                for plan in row['document']:
                    if plan['status'] == 'executing':
                        plan['status'] = 'manual_required'
                        plan['events'].append({'type': 'interrupted', 'code': 'PROCESS_INTERRUPTED',
                                               'at': now(), 'seq': len(plan['events']) + 1})
                conn.execute('UPDATE incident_repairs SET document=%s WHERE incident_id=%s',
                             (Jsonb(row['document']), row['incident_id']))


class MemoryRepairs:
    def worker_rule_requires_review(self, target_digest):
        with self.lock:
            return any(plan['status'] in {'executing', 'manual_required'}
                       and plan.get('rule_source', {}).get('target_digest') == target_digest
                       for iid, plans in self.repair_plans.items() if self.incidents[iid]['business_status'] != 'resolved'
                       for plan in plans)

    def get_repairs(self, iid, principal):
        with self.lock:
            self._incident(iid, principal, allow_repair=True)
            return deepcopy(self.repair_plans.get(iid, []))

    def repair_transaction(self, iid, principal, mutation):
        with self.lock:
            row = self._incident(iid, principal, allow_repair=True)
            if self.event_links.get(iid):
                raise IncidentError('EVENT_REPAIR_BLOCKED', 403)
            plans = deepcopy(self.repair_plans.get(iid, []))
            result = mutation(deepcopy(row), plans)
            self.repair_plans[iid] = plans
            return deepcopy(result)

    def recover_repairs(self):
        from incidents.support import now
        with self.lock:
            for plans in self.repair_plans.values():
                for plan in plans:
                    if plan['status'] == 'executing':
                        plan['status'] = 'manual_required'
                        plan['events'].append({'type': 'interrupted', 'code': 'PROCESS_INTERRUPTED', 'at': now(),
                                               'seq': len(plan['events']) + 1})

"""PostgreSQL queue. A lease permits admission, never a second model invocation."""
from threading import Lock
from time import perf_counter

from psycopg.types.json import Jsonb

from incidents.support import IncidentError
from storage.incidents import public_incident

FIELDS = """id::text,incident_id,revision,request_key,priority,state,reason,attempts,run_id,
    cancel_requested,created_at,updated_at,service,environment,rule,reserved,execution"""


_timing_lock = Lock()
_lock_seconds = 0.0
_lock_count = 0


def lock_stats():
    with _timing_lock:
        return _lock_seconds, _lock_count


def lock(conn):
    global _lock_seconds, _lock_count
    start = perf_counter()
    conn.execute('SELECT pg_advisory_xact_lock(724196035)')
    # Includes the DB round trip, not just time blocked in the lock manager.
    elapsed = perf_counter() - start
    with _timing_lock:
        _lock_seconds += elapsed
        _lock_count += 1


def paused(conn, scope):
    return conn.execute('''SELECT 1 FROM automation_pauses WHERE tenant_id=%s AND service=%s AND environment=%s
        AND paused''', scope).fetchone() is not None


def admit(conn, iid, row, claim, limit):
    # Called under the incident row lock, in the transaction inserting research_runs.
    lock(conn)
    job = conn.execute("""SELECT * FROM diagnosis_queue WHERE incident_id=%s AND state IN
        ('waiting','leased','running') FOR UPDATE""", (iid,)).fetchone()
    if not claim and job:
        raise IncidentError('DIAGNOSIS_ALREADY_QUEUED')
    scope = row['tenant_id'], row['document']['service'], row['document']['environment']
    if limit:
        n = conn.execute("""SELECT count(*) AS n FROM research_runs WHERE status='running' AND tenant_id=%s
            AND config #>> '{incident_snapshot,service}'=%s AND config #>> '{incident_snapshot,environment}'=%s""",
            scope).fetchone()['n']
        if n >= limit:
            raise IncidentError('SERVICE_BUSY', 429)
    if not claim:
        return
    if not job or job['lease'] != claim['lease'] or job['state'] != 'leased':
        raise IncidentError('LEASE_LOST')
    if row['revision'] != job['revision']:
        raise IncidentError('REVISION_CHANGED')
    if job['policy']:
        if paused(conn, scope):
            raise IncidentError('AUTOMATION_PAUSED')
        if not conn.execute("""SELECT 1 WHERE clock_timestamp() < %s::timestamptz
                AND (clock_timestamp() AT TIME ZONE 'UTC')::date=%s""",
                (job['policy']['expires_at'], job['budget_day'])).fetchone():
            raise IncidentError('AUTHORIZATION_EXPIRED')
    # FK to research_runs is assigned immediately after inserting the run.
    if not conn.execute("""UPDATE diagnosis_queue SET state='running',lease=NULL,expires_at=NULL,updated_at=now()
            WHERE id=%s AND expires_at>clock_timestamp() RETURNING id""", (job['id'],)).fetchone():
        raise IncidentError('LEASE_LOST')


def enqueue(conn, store, iid, actor, execution, max_pending, policy=None, rule=None, skip=None,
            max_auto_pending=0):
    row = store._incident_lock(conn, iid, actor)
    incident = public_incident(row)
    lock(conn)
    key = execution['request_key']
    # 重放已受理的请求优先于工单状态和容量检查。
    existing = conn.execute(f'SELECT {FIELDS} FROM diagnosis_queue WHERE incident_id=%s AND request_key=%s',
                            (iid, key)).fetchone()
    if existing:
        if execution != existing['execution']:
            raise IncidentError('REQUEST_KEY_REUSED')
        return existing
    if row['business_status'] in ('investigating','resolved'):
        raise IncidentError('INCIDENT_LOCKED')
    if conn.execute("""SELECT 1 FROM research_runs WHERE thread_id=%s AND config->>'request_key'=%s""",
                    (iid, key)).fetchone():
        raise IncidentError('REQUEST_KEY_REUSED')
    if conn.execute("""SELECT 1 FROM diagnosis_queue WHERE incident_id=%s AND state IN
            ('waiting','leased','running')""", (iid,)).fetchone():
        raise IncidentError('DIAGNOSIS_ALREADY_QUEUED')
    scope = actor.tenant_id, incident['service'], incident['environment']
    limit_reason = _queue_limit(conn, scope, rule, max_pending, max_auto_pending)
    skip = skip or limit_reason
    if policy and not skip:
        skip = _budget_limit(conn, scope, rule, policy, execution['model_budget'])
    return _insert(conn, iid, actor, incident, row['revision'], execution, policy, rule, skip)


def _queue_limit(conn, scope, rule, max_pending, max_auto_pending):
    """在入队锁内统计。已领取但尚未执行的任务仍占用等待名额。"""
    counts = conn.execute("""
        SELECT count(*) AS total,
               count(*) FILTER (WHERE tenant_id=%s AND service=%s AND environment=%s
                                AND rule IS NOT NULL) AS service_auto
        FROM diagnosis_queue WHERE state IN ('waiting', 'leased')
    """, scope).fetchone()
    if counts['total'] >= max_pending:
        if not rule:
            raise IncidentError('QUEUE_FULL', 429)
        return 'QUEUE_FULL'
    if rule and max_auto_pending and counts['service_auto'] >= max_auto_pending:
        return 'SERVICE_AUTO_QUEUE_FULL'
    return None


def _budget_limit(conn, scope, rule, policy, model_budget):
    cooldown = policy['cooldown_seconds']
    stats = conn.execute("""
        SELECT coalesce(sum(reserved) FILTER (WHERE budget_day=(now() AT TIME ZONE 'UTC')::date), 0) AS used,
               max(created_at) > clock_timestamp() - %s * interval '1 second' AS recent
        FROM diagnosis_queue
        WHERE tenant_id=%s AND service=%s AND environment=%s AND rule=%s AND reserved>0
    """, (cooldown, *scope, rule)).fetchone()
    if paused(conn, scope):
        return 'AUTOMATION_PAUSED'
    # 即使系统时钟回拨，冷却为 0 时也只检查每日预算。
    if cooldown and stats['recent']:
        return 'COOLDOWN'
    if stats['used'] + model_budget > policy['daily_calls']:
        return 'DAILY_BUDGET'
    return None


def record_initial_skip(conn, iid, actor, document, revision, execution, policy, rule, reason):
    """只在新建工单的同一事务中调用。跳过的任务不占队列名额，也不预留预算。"""
    if not rule or reason not in ('NOT_AUTHORIZED', 'AUTHORIZATION_EXPIRED'):
        raise ValueError('initial skip requires a rejected automatic request')
    _insert(conn, iid, actor, document, revision, execution, policy, rule, reason, return_job=False)


def _insert(conn, iid, actor, incident, revision, execution, policy, rule, skip, *, return_job=True):
    scope = actor.tenant_id, incident['service'], incident['environment']
    priority = {'critical': 4, 'high': 3, 'medium': 2, 'low': 1}.get(incident['reported_severity'], 0)
    reserved = execution['model_budget'] if policy and not skip else 0
    returning = f' RETURNING {FIELDS}' if return_job else ''
    cursor = conn.execute(f"""INSERT INTO diagnosis_queue(incident_id,tenant_id,service,environment,user_id,revision,
        request_key,execution,priority,rule,policy,state,reason,reserved,budget_day)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,(now() AT TIME ZONE 'UTC')::date){returning}""",
        (iid, *scope, actor.user_id, revision, execution['request_key'], Jsonb(execution), priority,
         rule, Jsonb(policy) if policy else None, 'skipped' if skip else 'waiting', skip, reserved))
    if return_job:
        return cursor.fetchone()


def reconcile(conn):
    conn.execute("""UPDATE diagnosis_queue q SET state=CASE
        WHEN EXISTS (SELECT 1 FROM run_operations op WHERE op.run_id=q.run_id
                     AND op.kind='model' AND op.status IN ('unknown','reserved')) THEN 'review'
        WHEN q.cancel_requested THEN 'cancelled'
        WHEN r.result #>> '{run_summary,termination_reason}' IN ('INTERRUPTED','UNKNOWN_MODEL_RESPONSE','MODEL_RESPONSE_UNKNOWN')
          OR (r.status='failed' AND q.execution->>'execution_mode'='live') THEN 'review'
        ELSE r.status END,
        reason=r.result #>> '{run_summary,termination_reason}',updated_at=now()
        FROM research_runs r WHERE q.state='running' AND q.run_id=r.run_id AND r.status<>'running'""")


def claim(conn, limit, total):
    lock(conn)
    reconcile(conn)
    conn.execute("""UPDATE diagnosis_queue SET state='waiting',lease=NULL,expires_at=NULL,updated_at=now()
        WHERE state='leased' AND expires_at<=clock_timestamp()""")
    return conn.execute("""WITH candidate AS (
        SELECT id FROM diagnosis_queue q WHERE state='waiting'
        AND (SELECT count(*) FROM research_runs WHERE status='running') +
            (SELECT count(*) FROM diagnosis_queue WHERE state='leased') < %s
        AND (SELECT count(*) FROM research_runs r WHERE r.status='running' AND r.tenant_id=q.tenant_id
             AND r.config #>> '{incident_snapshot,service}'=q.service
             AND r.config #>> '{incident_snapshot,environment}'=q.environment) +
            (SELECT count(*) FROM diagnosis_queue l WHERE l.state='leased' AND l.tenant_id=q.tenant_id
             AND l.service=q.service AND l.environment=q.environment) < %s
        ORDER BY created_at - priority * interval '2 minutes',id LIMIT 1 FOR UPDATE SKIP LOCKED)
        UPDATE diagnosis_queue q SET state='leased',lease=gen_random_uuid(),attempts=attempts+1,
        expires_at=clock_timestamp()+interval '30 seconds',updated_at=now()
        FROM candidate c WHERE q.id=c.id RETURNING q.*""", (total, limit)).fetchone()


def cancel(conn, job_id, actor):
    lock(conn)
    reconcile(conn)
    row = conn.execute(f"""UPDATE diagnosis_queue SET cancel_requested=true,
        state=CASE WHEN state='running' THEN state ELSE 'cancelled' END,
        reserved=CASE WHEN state='running' THEN reserved ELSE 0 END,updated_at=now()
        WHERE id=%s AND tenant_id=%s AND user_id=%s AND state IN ('waiting','leased','running')
        RETURNING {FIELDS}""",(job_id, actor.tenant_id, actor.user_id)).fetchone()
    if not row:
        raise IncidentError('JOB_NOT_ACTIVE', 409)
    return row


def cancel_requested(conn, run_id):
    return bool(conn.execute(
        'SELECT 1 FROM diagnosis_queue WHERE run_id=%s AND cancel_requested', (run_id,)
    ).fetchone())


def release_claim(conn, job, *, state, reason):
    """只释放本次领取的租约，重试时保留已预留的预算。"""
    conn.execute("""UPDATE diagnosis_queue SET state=%s,reason=%s,lease=NULL,expires_at=NULL,
        reserved=CASE WHEN %s THEN reserved ELSE 0 END,updated_at=now()
        WHERE id=%s AND lease=%s AND state='leased'""",
        (state, reason, state == 'waiting', job['id'], job['lease']))


def list_jobs(conn, actor):
    return conn.execute(f"""SELECT q.*, l.event_id::text FROM (
        SELECT {FIELDS} FROM diagnosis_queue WHERE tenant_id=%s AND user_id=%s
        ORDER BY state IN ('waiting','leased','running') DESC,created_at DESC LIMIT 100
        ) q LEFT JOIN event_ticket_links l ON l.incident_id=q.incident_id
        ORDER BY q.state IN ('waiting','leased','running') DESC,q.created_at DESC""",
        (actor.tenant_id, actor.user_id)).fetchall()


def set_paused(conn, actor, service, environment, value):
    lock(conn)
    conn.execute("""INSERT INTO automation_pauses(tenant_id,service,environment,actor,paused)
        VALUES (%s,%s,%s,%s,%s) ON CONFLICT(tenant_id,service,environment)
        DO UPDATE SET paused=excluded.paused,actor=excluded.actor,updated_at=now()""",
        (actor.tenant_id, service, environment, actor.user_id, value))


def queue_stats(conn):
    return conn.execute("""SELECT count(*) FILTER (WHERE state IN ('waiting','leased')) AS depth,
        count(*) FILTER (WHERE reason='DAILY_BUDGET') AS rejected,
        greatest(extract(epoch FROM now()-min(created_at) FILTER
            (WHERE state IN ('waiting','leased'))),0) AS oldest,
        count(*) FILTER (WHERE reason='SERVICE_AUTO_QUEUE_FULL') AS capped
        FROM diagnosis_queue""").fetchone()

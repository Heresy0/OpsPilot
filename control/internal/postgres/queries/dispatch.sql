-- name: Backlogs :many
SELECT a.source, a.service, a.environment, count(*) AS depth
FROM opspilot_control.incident_jobs j
JOIN opspilot_control.alerts a ON a.id = j.alert_id
WHERE j.state IN ('pending', 'running')
GROUP BY a.source, a.service, a.environment;

-- Match the two partial indexes used by Claim. Look up each alert by primary
-- key without locking the job while waiting for a dispatch permit.
-- name: Dispatchable :one
SELECT (EXISTS (
    SELECT 1 FROM opspilot_control.alerts a
    WHERE a.source = $1 AND a.service = $2 AND a.environment = $3
) AND (EXISTS (
    SELECT 1 FROM opspilot_control.incident_jobs j
    WHERE j.state = 'pending' AND j.available_at <= statement_timestamp()
      AND (SELECT (a.source, a.service, a.environment) = ($1, $2, $3)
           FROM opspilot_control.alerts a WHERE a.id = j.alert_id)
) OR EXISTS (
    SELECT 1 FROM opspilot_control.incident_jobs j
    WHERE j.state = 'running' AND j.lease_expires_at <= statement_timestamp()
      AND (SELECT (a.source, a.service, a.environment) = ($1, $2, $3)
           FROM opspilot_control.alerts a WHERE a.id = j.alert_id)
)))::bool AS ready;

-- A stale worker cannot confirm or fail a job after its lease expires.
-- name: FinishJob :one
WITH finished AS (
    UPDATE opspilot_control.incident_jobs
    SET state = sqlc.arg(state), last_error = left(sqlc.narg(reason)::text, 240),
        available_at = coalesce(sqlc.narg(retry_at)::timestamptz, available_at),
        lease_token = NULL, lease_expires_at = NULL, updated_at = clock_timestamp()
    WHERE id = sqlc.arg(id)::text::uuid AND lease_token = sqlc.arg(lease_token)::text::uuid
      AND state = 'running' AND lease_expires_at > clock_timestamp()
    RETURNING id, event_id, state, last_error
), changed AS (
    UPDATE opspilot_control.events e
    SET revision = e.revision + 1, updated_at = clock_timestamp()
    FROM finished f
    WHERE e.id = f.event_id AND f.state IN ('completed', 'failed')
    RETURNING e.id, e.revision, e.updated_at, f.id AS job_id, f.state, f.last_error
), logged AS (
    INSERT INTO opspilot_control.event_timeline (
        event_id, revision, action, job_id, reason, occurred_at, received_at
    )
    SELECT id, revision, CASE WHEN state = 'completed' THEN 'ticket_delivered' ELSE 'ticket_failed' END,
           job_id, coalesce(last_error, 'receipt_confirmed'), updated_at, updated_at
    FROM changed
)
SELECT EXISTS (SELECT FROM finished) AS found;

-- name: RetryJob :execrows
WITH retried AS (
    UPDATE opspilot_control.incident_jobs j
    SET state = 'pending', available_at = now(), updated_at = now()
    FROM opspilot_control.alerts a
    LEFT JOIN opspilot_control.event_alerts m ON m.alert_id = a.id
    WHERE a.id::text = sqlc.arg(alert_id)::text AND a.source = sqlc.arg(source)
      AND a.service = sqlc.arg(service) AND a.environment = sqlc.arg(environment)
      AND j.state = 'failed'
      AND (j.event_id = m.event_id OR (m.alert_id IS NULL AND j.alert_id = a.id))
    RETURNING j.id, j.event_id, j.last_error, j.attempt
), changed AS (
    UPDATE opspilot_control.events e
    SET revision = e.revision + 1, updated_at = clock_timestamp()
    FROM retried r WHERE e.id = r.event_id
    RETURNING e.id, e.revision, e.updated_at, r.id AS job_id
), logged AS (
    INSERT INTO opspilot_control.event_timeline (
        event_id, revision, action, job_id, actor, reason, occurred_at, received_at
    )
    SELECT id, revision, 'ticket_retried', job_id, sqlc.arg(actor)::text, sqlc.arg(reason)::text, updated_at, updated_at
    FROM changed
)
INSERT INTO opspilot_control.retry_audit (job_id, actor, reason, previous_error, attempt)
SELECT id, sqlc.arg(actor), sqlc.arg(reason), last_error, attempt FROM retried;

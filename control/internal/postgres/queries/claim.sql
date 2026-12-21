-- Scan the pending and expired indexes separately. Each job looks up its
-- immutable alert by ID so the plan need not sort or join the entire backlog.
-- name: ClaimJob :one
WITH registered AS (
    SELECT EXISTS (SELECT 1 FROM opspilot_control.alerts a
       WHERE a.source = $1 AND a.service = $2 AND a.environment = $3) AS present
), pending AS (
    SELECT job.id, job.available_at AS due
    FROM opspilot_control.incident_jobs AS job
    WHERE job.state = 'pending' AND job.available_at <= statement_timestamp()
        AND (SELECT present FROM registered)
        AND (SELECT (a.source, a.service, a.environment) = ($1, $2, $3)
             FROM opspilot_control.alerts a WHERE a.id = job.alert_id)
    ORDER BY job.available_at, job.id
    LIMIT 1 FOR UPDATE OF job SKIP LOCKED
), expired AS (
    SELECT job.id, job.lease_expires_at AS due
    FROM opspilot_control.incident_jobs AS job
    WHERE job.state = 'running' AND job.lease_expires_at <= statement_timestamp()
        AND (SELECT present FROM registered)
        AND (SELECT (a.source, a.service, a.environment) = ($1, $2, $3)
             FROM opspilot_control.alerts a WHERE a.id = job.alert_id)
    ORDER BY job.lease_expires_at, job.id
    LIMIT 1 FOR UPDATE OF job SKIP LOCKED
), next_job AS (
    SELECT id FROM (SELECT id, due FROM pending UNION ALL SELECT id, due FROM expired) AS candidates
    ORDER BY due, id LIMIT 1
), leased AS (
    UPDATE opspilot_control.incident_jobs AS job
    SET state = 'running', lease_token = gen_random_uuid(), attempt = job.attempt + 1,
        lease_expires_at = clock_timestamp() + (sqlc.arg(lease_micros)::bigint * interval '1 microsecond'),
        updated_at = clock_timestamp()
    FROM next_job
    WHERE job.id = next_job.id
    RETURNING job.id, job.alert_id, job.lease_token, job.attempt, job.created_at,
              job.trigger_name, job.trigger_severity, job.trigger_ends_at, job.trigger_ends_at_ns,
              job.event_id, job.event_revision, job.ticket_reason
)
SELECT leased.id::text AS id, leased.lease_token::text AS lease_token, leased.attempt,
       alert.source, alert.service, alert.environment, alert.version, alert.fingerprint,
       alert.starts_at, alert.starts_at_ns, leased.trigger_ends_at, leased.trigger_ends_at_ns,
       leased.trigger_name, leased.trigger_severity,
       coalesce(leased.event_id::text, '')::text AS event_id,
       coalesce(leased.event_revision, 0)::bigint AS event_revision,
       coalesce(leased.ticket_reason, '')::text AS ticket_reason,
       greatest(0, extract(epoch from statement_timestamp() - leased.created_at))::float8 AS age_seconds
FROM leased JOIN opspilot_control.alerts AS alert ON alert.id = leased.alert_id;

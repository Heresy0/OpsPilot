-- Start time and ID stay immutable if recovery arrives between pages.
-- name: ListAlerts :many
SELECT a.id::text AS id, a.name, a.fingerprint, a.version, a.severity, a.status,
       a.starts_at, a.starts_at_ns, a.ends_at, a.ends_at_ns, a.received_at,
       coalesce(j.state, 'none') AS dispatch, coalesce(j.attempt, 0) AS attempts,
       j.last_error, j.id AS job_id, e.id AS event_id, j.ticket_reason, e.active_count,
       coalesce(e.policy_snapshot->>'ticket_mode', '')::text AS ticket_mode,
       coalesce(e.policy_snapshot->>'min_active_instances', '0')::int AS minimum
FROM opspilot_control.alerts a
LEFT JOIN opspilot_control.event_alerts m ON m.alert_id = a.id
LEFT JOIN opspilot_control.events e ON e.id = m.event_id
LEFT JOIN opspilot_control.incident_jobs j ON j.event_id = m.event_id
    OR (m.alert_id IS NULL AND j.alert_id = a.id)
WHERE a.source = sqlc.arg(source) AND a.service = sqlc.arg(service) AND a.environment = sqlc.arg(environment)
  AND (sqlc.arg(status)::text = '' OR a.status = sqlc.arg(status))
  AND (sqlc.arg(dispatch)::text = '' OR coalesce(j.state, 'none') = sqlc.arg(dispatch))
  AND (sqlc.narg(incident_id)::uuid IS NULL OR j.id = sqlc.narg(incident_id))
  AND (sqlc.arg(rule)::text = '' OR a.name = sqlc.arg(rule))
  AND (sqlc.narg(cursor_id)::uuid IS NULL OR (a.starts_at, a.starts_at_ns, a.id) < (
      SELECT c.starts_at, c.starts_at_ns, c.id FROM opspilot_control.alerts c
      WHERE c.id = sqlc.narg(cursor_id) AND c.source = sqlc.arg(source)
        AND c.service = sqlc.arg(service) AND c.environment = sqlc.arg(environment)
  ))
ORDER BY a.starts_at DESC, a.starts_at_ns DESC, a.id DESC
LIMIT sqlc.arg(page_size);

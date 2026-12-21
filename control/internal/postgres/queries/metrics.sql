-- name: DispatchMetrics :one
SELECT greatest(0, extract(epoch FROM now() - min(created_at) FILTER (WHERE state != 'failed')))::float8 AS oldest_seconds,
       count(*) FILTER (WHERE state != 'failed') AS depth,
       count(*) FILTER (WHERE state = 'failed') AS failed,
       (SELECT count(*) FROM pg_catalog.pg_stat_activity
        WHERE datname = current_database() AND wait_event_type = 'Lock') AS waiting_locks
FROM opspilot_control.incident_jobs
WHERE state IN ('pending', 'running', 'failed');

-- The event ID has already been authorized in this read-only transaction.
-- name: ListTimeline :many
SELECT seq, event_id::text AS event_id, revision, action, alert_id, job_id,
       actor, reason, occurred_at, occurred_at_ns, received_at
FROM opspilot_control.event_timeline
WHERE event_id = sqlc.arg(event_id)::text::uuid AND seq > sqlc.arg(after_seq)
ORDER BY seq
LIMIT sqlc.arg(page_size);

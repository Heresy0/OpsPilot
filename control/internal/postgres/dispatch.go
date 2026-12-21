package postgres

import (
	"context"
	"errors"
	"time"

	"github.com/jackc/pgx/v5"

	"opspilot/control/internal/dispatch"
	"opspilot/control/internal/intake"
	"opspilot/control/internal/routing"
)

// Walk each partial index in its own order, checking scope by immutable alert
// ID. Keeping this lookup correlated prevents plans which sort or repeatedly
// join the entire backlog after ANALYZE changes the cardinality estimates.
const claimJobSQL = `
WITH registered AS (
    SELECT EXISTS (SELECT 1 FROM opspilot_control.alerts
       WHERE source=$1 AND service=$2 AND environment=$3) AS present
), pending AS (
    SELECT job.id, job.available_at AS due
    FROM opspilot_control.incident_jobs AS job
    WHERE job.state = 'pending' AND job.available_at <= statement_timestamp()
        AND (SELECT present FROM registered)
        AND (SELECT (source,service,environment)=($1,$2,$3) FROM opspilot_control.alerts WHERE id=job.alert_id)
    ORDER BY job.available_at, job.id
    LIMIT 1 FOR UPDATE OF job SKIP LOCKED
), expired AS (
    SELECT job.id, job.lease_expires_at AS due
    FROM opspilot_control.incident_jobs AS job
    WHERE job.state = 'running' AND job.lease_expires_at <= statement_timestamp()
        AND (SELECT present FROM registered)
        AND (SELECT (source,service,environment)=($1,$2,$3) FROM opspilot_control.alerts WHERE id=job.alert_id)
    ORDER BY job.lease_expires_at, job.id
    LIMIT 1 FOR UPDATE OF job SKIP LOCKED
), next_job AS (
    SELECT id FROM (SELECT * FROM pending UNION ALL SELECT * FROM expired) AS candidates
    ORDER BY due, id LIMIT 1
), leased AS (
    UPDATE opspilot_control.incident_jobs AS job
    SET state = 'running', lease_token = gen_random_uuid(), attempt = job.attempt + 1,
        lease_expires_at = clock_timestamp() + ($4::bigint * interval '1 microsecond'), updated_at = clock_timestamp()
    FROM next_job
    WHERE job.id = next_job.id
    RETURNING job.*
)
SELECT leased.id::text, leased.lease_token::text, leased.attempt,
       alert.source, alert.service, alert.environment, alert.version, alert.fingerprint,
       alert.starts_at, alert.starts_at_ns, leased.trigger_ends_at, leased.trigger_ends_at_ns,
       leased.trigger_name, leased.trigger_severity,
       coalesce(leased.event_id::text,''),coalesce(leased.event_revision,0),coalesce(leased.ticket_reason,''),
       greatest(0, extract(epoch from statement_timestamp()-leased.created_at))::float8
FROM leased JOIN opspilot_control.alerts AS alert ON alert.id = leased.alert_id
`

func (s *Store) Claim(ctx context.Context, scope routing.Scope, lease time.Duration) (*dispatch.Job, error) {
	if lease < time.Microsecond {
		return nil, errors.New("job lease must be at least one microsecond")
	}
	// A firing accepted before a resolution still dispatches its historical
	// incident. Always dispatch the original firing payload, even after a retry.
	job := dispatch.Job{Alert: intake.Alert{Status: "firing"}}
	var age float64
	var startsAtNS int16
	var endsAtNS *int16
	err := s.pool.QueryRow(ctx, claimJobSQL, scope.Source, scope.Service, scope.Environment, lease.Microseconds()).Scan(
		&job.ID, &job.LeaseToken, &job.Attempt,
		&job.Scope.Source, &job.Scope.Service, &job.Scope.Environment, &job.Scope.Version, &job.Alert.Fingerprint,
		&job.Alert.StartsAt, &startsAtNS, &job.Alert.EndsAt, &endsAtNS, &job.Alert.Name, &job.Alert.Severity,
		&job.EventID, &job.EventRevision, &job.TicketReason, &age,
	)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	job.Wait = time.Duration(age * float64(time.Second))
	job.Alert.StartsAt = job.Alert.StartsAt.UTC().Add(time.Duration(startsAtNS))
	if job.Alert.EndsAt != nil {
		endsAt := job.Alert.EndsAt.UTC().Add(time.Duration(*endsAtNS))
		job.Alert.EndsAt = &endsAt
	}
	return &job, nil
}

func (s *Store) Complete(ctx context.Context, id, leaseToken string) error {
	return s.finishJob(ctx, id, leaseToken, "completed", nil, nil)
}

func (s *Store) Fail(ctx context.Context, id, leaseToken, reason string, retryAt *time.Time) error {
	if retryAt == nil {
		return s.finishJob(ctx, id, leaseToken, "failed", &reason, nil)
	}
	return s.finishJob(ctx, id, leaseToken, "pending", &reason, retryAt)
}

func (s *Store) finishJob(ctx context.Context, id, leaseToken, state string, reason *string, retryAt *time.Time) error {
	var found bool
	err := s.pool.QueryRow(ctx, `
        WITH finished AS (
        UPDATE opspilot_control.incident_jobs
		SET state = $3, last_error = left($4, 240), available_at = COALESCE($5, available_at),
		    lease_token = NULL, lease_expires_at = NULL, updated_at = clock_timestamp()
		WHERE id = $1::text::uuid AND lease_token = $2::text::uuid
		    AND state = 'running' AND lease_expires_at > clock_timestamp()
        RETURNING id,event_id,state,last_error
        ), changed AS (
            UPDATE opspilot_control.events e SET revision=e.revision+1,updated_at=clock_timestamp()
            FROM finished f WHERE e.id=f.event_id AND f.state IN ('completed','failed')
            RETURNING e.id,e.revision,e.updated_at,f.id AS job_id,f.state,f.last_error
        ), logged AS (
            INSERT INTO opspilot_control.event_timeline(event_id,revision,action,job_id,reason,occurred_at,received_at)
            SELECT id,revision,CASE WHEN state='completed' THEN 'ticket_delivered' ELSE 'ticket_failed' END,
                job_id,coalesce(last_error,'receipt_confirmed'),updated_at,updated_at FROM changed
        ) SELECT EXISTS(SELECT FROM finished)
    `, id, leaseToken, state, reason, retryAt).Scan(&found)
	if err != nil {
		return err
	}
	if !found {
		return dispatch.ErrLeaseLost
	}
	return nil
}

func (s *Store) Dispatchable(ctx context.Context, scope routing.Scope) (bool, error) {
	var ready bool
	// Match claimJobSQL's two partial indexes. A join can rescan all alerts
	// in a small route for every unrelated job before the first ANALYZE.
	// Check by primary key, without locking a job while acquiring the permit.
	err := s.pool.QueryRow(ctx, `SELECT EXISTS (
		SELECT 1 FROM opspilot_control.alerts WHERE source=$1 AND service=$2 AND environment=$3
	) AND (EXISTS (
		SELECT 1 FROM opspilot_control.incident_jobs j
		WHERE j.state='pending' AND j.available_at<=statement_timestamp()
		  AND (SELECT (source,service,environment)=($1,$2,$3) FROM opspilot_control.alerts WHERE id=j.alert_id)
	) OR EXISTS (
		SELECT 1 FROM opspilot_control.incident_jobs j
		WHERE j.state='running' AND j.lease_expires_at<=statement_timestamp()
		  AND (SELECT (source,service,environment)=($1,$2,$3) FROM opspilot_control.alerts WHERE id=j.alert_id)
	))`,
		scope.Source, scope.Service, scope.Environment).Scan(&ready)
	return ready, err
}

func (s *Store) Backlogs(ctx context.Context) (map[[3]string]int64, error) {
	rows, err := s.pool.Query(ctx, `SELECT a.source,a.service,a.environment,count(*)
		FROM opspilot_control.incident_jobs j JOIN opspilot_control.alerts a ON j.alert_id=a.id
		WHERE j.state IN ('pending','running') GROUP BY 1,2,3`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := map[[3]string]int64{}
	for rows.Next() {
		var k [3]string
		var n int64
		if err := rows.Scan(&k[0], &k[1], &k[2], &n); err != nil {
			return nil, err
		}
		out[k] = n
	}
	return out, rows.Err()
}

func (s *Store) Retry(ctx context.Context, scope routing.Scope, id, actor, reason string) (bool, error) {
	tag, err := s.pool.Exec(ctx, `WITH retried AS (
            UPDATE opspilot_control.incident_jobs j SET state='pending',available_at=now(),updated_at=now()
            FROM opspilot_control.alerts a LEFT JOIN opspilot_control.event_alerts m ON m.alert_id=a.id
            WHERE a.id::text=$1 AND a.source=$2 AND a.service=$3 AND a.environment=$4 AND j.state='failed'
              AND (j.event_id=m.event_id OR (m.alert_id IS NULL AND j.alert_id=a.id))
            RETURNING j.id,j.event_id,j.last_error,j.attempt
        ), changed AS (
            UPDATE opspilot_control.events e SET revision=e.revision+1,updated_at=clock_timestamp()
            FROM retried r WHERE e.id=r.event_id RETURNING e.id,e.revision,e.updated_at,r.id AS job_id
        ), logged AS (
            INSERT INTO opspilot_control.event_timeline(event_id,revision,action,job_id,actor,reason,occurred_at,received_at)
            SELECT id,revision,'ticket_retried',job_id,$5,$6,updated_at,updated_at FROM changed
        )
        INSERT INTO opspilot_control.retry_audit(job_id,actor,reason,previous_error,attempt)
        SELECT id,$5,$6,last_error,attempt FROM retried`, id, scope.Source, scope.Service, scope.Environment, actor, reason)
	if err != nil {
		return false, err
	}
	queued := tag.RowsAffected() == 1
	if queued && s.Wake != nil {
		s.Wake(scope, 1)
	}
	return queued, nil
}

package main

import (
	"context"
	_ "embed"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
)

//go:embed schema.sql
var postgresSchema string

//go:embed v2.sql
var upgradeV2 string

//go:embed v3.sql
var upgradeV3 string

const controlSchemaVersion = 3

var (
	ErrDeploymentConflict = errors.New("deployment ID already exists with different data")
	ErrLeaseLost          = errors.New("job lease expired or no longer belongs to this worker")
	ErrSchemaVersion      = errors.New("unsupported control schema version")
)

type PostgresStore struct {
	events      eventConfig
	memberStats memberStatsCache
	intakes     intakeBatches
	pool        *pgxpool.Pool
	writers     chan struct{}
	batchWrite  bool
	afterCommit func(Scope, time.Time, map[string]counts)
	wake        func(Scope, uint64)
	heat        *hotspots
}

type counts struct {
	NewInstances int64 `json:"new_instances"`
	NewMembers   int64 `json:"new_members"`
	NewEvents    int64 `json:"new_events"`
	Firing       int64 `json:"firing"`
	Resolved     int64 `json:"resolved"`
	NewJobs      int64 `json:"new_jobs"`
}

type receivedAtKey struct{}

func openStore(ctx context.Context, dsn string) (*PostgresStore, error) {
	pool, err := pgxpool.New(ctx, dsn)
	if err != nil {
		return nil, fmt.Errorf("open control database: %w", err)
	}
	if err := bootstrapStore(ctx, pool); err != nil {
		pool.Close()
		return nil, fmt.Errorf("initialize control schema: %w", err)
	}
	// Reserve some connections for dispatch, health and the read endpoints.
	return &PostgresStore{pool: pool, writers: make(chan struct{}, max(1, min(12, int(pool.Config().MaxConns)-2)))}, nil
}

func bootstrapStore(ctx context.Context, pool *pgxpool.Pool) error {
	tx, err := pool.Begin(ctx)
	if err != nil {
		return err
	}
	defer tx.Rollback(ctx)
	if _, err := tx.Exec(ctx, "SELECT pg_advisory_xact_lock(2043579234, 1)"); err != nil {
		return err
	}
	var hasVersions bool
	if err := tx.QueryRow(ctx, "SELECT to_regclass('opspilot_control.schema_versions') IS NOT NULL").Scan(&hasVersions); err != nil {
		return err
	}
	var installed int
	if hasVersions {
		var count int
		err := tx.QueryRow(ctx, "SELECT COALESCE(MAX(version), 0), count(*) FROM opspilot_control.schema_versions").Scan(&installed, &count)
		if err != nil {
			return err
		}
		if installed != count || installed > controlSchemaVersion {
			return fmt.Errorf("%w: installed %d (%d migrations), expected %d", ErrSchemaVersion, installed, count, controlSchemaVersion)
		}
	}
	migrations := [controlSchemaVersion]string{postgresSchema, upgradeV2, upgradeV3}
	for _, migration := range migrations[installed:] {
		if _, err := tx.Exec(ctx, migration); err != nil {
			return err
		}
	}
	return tx.Commit(ctx)
}

func (s *PostgresStore) Close() {
	s.pool.Close()
}

func (s *PostgresStore) Ready(ctx context.Context) error {
	return s.pool.Ping(ctx)
}

// PostgreSQL timestamps have microsecond precision. Keep the remainder for exact
// occurrence identity, immutable dispatch payloads, and deployment ordering.
func timeParts(t time.Time) (time.Time, int16) {
	return t.UTC().Truncate(time.Microsecond), int16(t.Nanosecond() % 1000)
}

// Only a newly inserted firing is safe to dispatch independently. An
// existing occurrence may belong to an event created by another receiver,
// including one that committed while this INSERT waited for its key.
const insertOccurrence = `
WITH occurrence AS (
    INSERT INTO opspilot_control.alerts (
        source, service, environment, version, fingerprint, name, severity, status,
        starts_at, starts_at_ns, ends_at, ends_at_ns
    )
`

const dispatchNew = `
    ON CONFLICT (source, service, environment, fingerprint, starts_at, starts_at_ns) DO NOTHING
    RETURNING id, name, severity, ends_at, ends_at_ns
)
INSERT INTO opspilot_control.incident_jobs (alert_id, trigger_name, trigger_severity, trigger_ends_at, trigger_ends_at_ns)
SELECT id, name, severity, ends_at, ends_at_ns FROM occurrence
`

const saveAlertSQL = insertOccurrence + `
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
` + dispatchNew

// One statement for the entire sorted batch. WITH ORDINALITY retains the
// exact same lock order as the serial writer, independent of DB collation.
const saveBatchSQL = insertOccurrence + `
    SELECT $1, $2, $3, $4, fp, name, severity, 'firing', started, ns, ended, end_ns
    FROM unnest($5::text[], $6::text[], $7::text[], $8::timestamptz[],
                $9::smallint[], $10::timestamptz[], $11::smallint[])
        WITH ORDINALITY AS batch(fp,name,severity,started,ns,ended,end_ns,ord)
    ORDER BY ord
` + dispatchNew

func batchArgs(scope Scope, alerts []Alert) []any {
	n := len(alerts)
	fingerprints, names, levels := make([]string, n), make([]string, n), make([]string, n)
	starts, ns := make([]time.Time, n), make([]int16, n)
	ends, endNS := make([]*time.Time, n), make([]*int16, n)
	for i, a := range alerts {
		fingerprints[i], names[i], levels[i] = a.Fingerprint, a.Name, a.Severity
		starts[i], ns[i] = timeParts(a.StartsAt)
		if a.EndsAt != nil {
			at, remainder := timeParts(*a.EndsAt)
			ends[i], endNS[i] = &at, &remainder
		}
	}
	return []any{scope.Source, scope.Service, scope.Environment, scope.Version,
		fingerprints, names, levels, starts, ns, ends, endNS}
}

func alertArgs(scope Scope, alert Alert) []any {
	startsAt, startsAtNS := timeParts(alert.StartsAt)
	var endsAt *time.Time
	var endsAtNS *int16
	if alert.EndsAt != nil {
		at, ns := timeParts(*alert.EndsAt)
		endsAt, endsAtNS = &at, &ns
	}
	return []any{
		scope.Source, scope.Service, scope.Environment, scope.Version,
		alert.Fingerprint, alert.Name, alert.Severity, alert.Status,
		startsAt, startsAtNS, endsAt, endsAtNS}
}

func orderAlerts(alerts []Alert) []Alert {
	// Lock occurrences in a consistent order across overlapping batches. Keep
	// the sender's order when the batch contains updates for the same occurrence.
	ordered := slices.Clone(alerts)
	slices.SortStableFunc(ordered, func(a, b Alert) int {
		if a.Fingerprint != b.Fingerprint {
			return strings.Compare(a.Fingerprint, b.Fingerprint)
		}
		return a.StartsAt.Compare(b.StartsAt)
	})
	return ordered
}

func (s *PostgresStore) SaveAlerts(ctx context.Context, scope Scope, alerts []Alert) error {
	received, ok := ctx.Value(receivedAtKey{}).(time.Time)
	if !ok {
		received = time.Now()
	}
	timer := time.NewTimer(time.Second)
	defer timer.Stop()
	select {
	case s.writers <- struct{}{}:
		defer func() { <-s.writers }()
	case <-timer.C:
		refused.Add(1)
		return errors.New("alert writers busy")
	case <-ctx.Done():
		return ctx.Err()
	}
	if len(alerts) == 0 {
		return nil
	}
	route := s.events[scope]
	if route == nil {
		// A legacy single-source configuration has no event owner. A
		// conflict still needs the membership check below, never an upsert.
		route = &eventRoute{}
	}
	if s.batchWrite && len(alerts) == 1 && alerts[0].Status == "firing" {
		if policy := route.policies[alerts[0].Name]; policy != nil {
			return s.saveSingle(ctx, scope, route, policy, alerts[0], received)
		}
	}
	ordered := orderAlerts(alerts)
	if independentFirings(route, ordered) {
		inserted, err := s.insertIndependent(ctx, scope, ordered, received)
		if err != nil || inserted {
			return err
		}
	}
	return s.saveGrouped(ctx, scope, route, ordered, alerts, []time.Time{received})
}

func independentFirings(route *eventRoute, ordered []Alert) bool {
	for i, a := range ordered {
		if a.Status != "firing" || route.policies[a.Name] != nil || i > 0 && keyFor(a) == keyFor(ordered[i-1]) {
			return false
		}
	}
	return true
}

// The independent path never updates an occurrence. If any key already
// exists, roll back the whole batch before reserving it in saveGrouped.
// A singleton conflict is a no-op. Errors (including uncertain commits)
// never fall back. Only the final committed result can update counters.
func (s *PostgresStore) insertIndependent(ctx context.Context, scope Scope, ordered []Alert, received time.Time) (bool, error) {
	if s.batchWrite && len(ordered) == 1 {
		// The statement is the transaction. Exec waits for its commit.
		tag, err := s.pool.Exec(ctx, saveAlertSQL, alertArgs(scope, ordered[0])...)
		if err != nil {
			var dbErr *pgconn.PgError
			if !pgconn.SafeToRetry(err) && !errors.As(err, &dbErr) {
				uncertainCommits.Add(1)
			}
			return false, fmt.Errorf("persist alert: %w", err)
		}
		if tag.RowsAffected() != 1 {
			return false, nil
		}
	} else {
		tx, err := s.pool.Begin(ctx)
		if err != nil {
			return false, err
		}
		defer tx.Rollback(ctx)
		if s.batchWrite {
			tag, err := tx.Exec(ctx, saveBatchSQL, batchArgs(scope, ordered)...)
			if err != nil || tag.RowsAffected() != int64(len(ordered)) {
				return false, err
			}
		} else {
			for _, a := range ordered {
				tag, err := tx.Exec(ctx, saveAlertSQL, alertArgs(scope, a)...)
				if err != nil || tag.RowsAffected() != 1 {
					return false, err
				}
			}
		}
		if err := tx.Commit(ctx); err != nil {
			if !errors.Is(err, pgx.ErrTxCommitRollback) {
				uncertainCommits.Add(1)
			}
			return false, err
		}
	}
	delta := map[string]counts{}
	for _, a := range ordered {
		c := delta[a.Name]
		c.Firing++
		c.NewInstances++
		c.NewJobs++
		delta[a.Name] = c
	}
	s.committed(scope, received, delta, uint64(len(ordered)))
	return true, nil
}

func (s *PostgresStore) committed(scope Scope, received time.Time, deltas map[string]counts, created uint64) {
	for _, c := range deltas {
		newInstances.Add(uint64(c.NewInstances))
		newMembers.Add(uint64(c.NewMembers))
		newEvents.Add(uint64(c.NewEvents))
		firingJobs.Add(uint64(c.NewJobs))
	}
	newJobs.Add(created)
	if created != 0 && s.wake != nil {
		s.wake(scope, created)
	}
	if s.afterCommit != nil && len(deltas) > 0 {
		s.afterCommit(scope, received, deltas)
	}
}

func (s *PostgresStore) PutDeployment(ctx context.Context, source string, deployment Deployment) error {
	at, ns := timeParts(deployment.OccurredAt)
	tag, err := s.pool.Exec(ctx, `
		INSERT INTO opspilot_control.deployments (
		    source, service, environment, deployment_id, version, occurred_at, occurred_at_ns, url
		)
		VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
		ON CONFLICT (source, service, environment, deployment_id) DO NOTHING
	`, source, deployment.Service, deployment.Environment, deployment.ID, deployment.Version, at, ns, deployment.URL)
	if err != nil || tag.RowsAffected() == 1 {
		return err
	}

	// The insert has resolved any concurrent claim on this ID. A fresh
	// statement can now compare the committed immutable payload.
	var same bool
	err = s.pool.QueryRow(ctx, `
		SELECT version = $5 AND occurred_at = $6 AND occurred_at_ns = $7 AND url = $8
		FROM opspilot_control.deployments
		WHERE source = $1 AND service = $2 AND environment = $3 AND deployment_id = $4
	`, source, deployment.Service, deployment.Environment, deployment.ID, deployment.Version, at, ns, deployment.URL).Scan(&same)
	if err != nil {
		return err
	}
	if !same {
		return ErrDeploymentConflict
	}
	return nil
}

func (s *PostgresStore) ListDeployments(ctx context.Context, source, service, environment string, start, end time.Time) ([]Deployment, error) {
	startAt, startNS := timeParts(start)
	endAt, endNS := timeParts(end)
	rows, err := s.pool.Query(ctx, `
		SELECT deployment_id, version, occurred_at, occurred_at_ns, url
		FROM opspilot_control.deployments
		WHERE source = $1 AND service = $2 AND environment = $3
		    AND (occurred_at, occurred_at_ns) >= ($4, $5)
		    AND (occurred_at, occurred_at_ns) <= ($6, $7)
		ORDER BY occurred_at DESC, occurred_at_ns DESC, deployment_id DESC
		LIMIT 10
	`, source, service, environment, startAt, startNS, endAt, endNS)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	deployments := make([]Deployment, 0, 10)
	for rows.Next() {
		deployment := Deployment{Service: service, Environment: environment}
		var ns int16
		if err := rows.Scan(&deployment.ID, &deployment.Version, &deployment.OccurredAt, &ns, &deployment.URL); err != nil {
			return nil, err
		}
		deployment.OccurredAt = deployment.OccurredAt.UTC().Add(time.Duration(ns))
		deployments = append(deployments, deployment)
	}
	return deployments, rows.Err()
}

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

func (s *PostgresStore) Claim(ctx context.Context, scope Scope, lease time.Duration) (*Job, error) {
	if lease < time.Microsecond {
		return nil, errors.New("job lease must be at least one microsecond")
	}
	// A firing accepted before a resolution still dispatches its historical
	// incident. Always dispatch the original firing payload, even after a retry.
	job := Job{Alert: Alert{Status: "firing"}}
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

func (s *PostgresStore) Complete(ctx context.Context, id, leaseToken string) error {
	return s.finishJob(ctx, id, leaseToken, "completed", nil, nil)
}

func (s *PostgresStore) Fail(ctx context.Context, id, leaseToken, reason string, retryAt *time.Time) error {
	if retryAt == nil {
		return s.finishJob(ctx, id, leaseToken, "failed", &reason, nil)
	}
	return s.finishJob(ctx, id, leaseToken, "pending", &reason, retryAt)
}

func (s *PostgresStore) finishJob(ctx context.Context, id, leaseToken, state string, reason *string, retryAt *time.Time) error {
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
		return ErrLeaseLost
	}
	return nil
}

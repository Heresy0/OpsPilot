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
	"github.com/jackc/pgx/v5/pgxpool"
)

//go:embed schema.sql
var postgresSchema string

//go:embed v2.sql
var upgradeV2 string

const controlSchemaVersion = 2

var (
	ErrDeploymentConflict = errors.New("deployment ID already exists with different data")
	ErrLeaseLost          = errors.New("job lease expired or no longer belongs to this worker")
	ErrSchemaVersion      = errors.New("unsupported control schema version")
)

type PostgresStore struct {
	pool *pgxpool.Pool
}

func openStore(ctx context.Context, dsn string) (*PostgresStore, error) {
	pool, err := pgxpool.New(ctx, dsn)
	if err != nil {
		return nil, fmt.Errorf("open control database: %w", err)
	}
	if err := bootstrapStore(ctx, pool); err != nil {
		pool.Close()
		return nil, fmt.Errorf("initialize control schema: %w", err)
	}
	return &PostgresStore{pool: pool}, nil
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
	if hasVersions {
		var installed int
		if err := tx.QueryRow(ctx, "SELECT COALESCE(MAX(version), 0) FROM opspilot_control.schema_versions").Scan(&installed); err != nil {
			return err
		}
		if installed == controlSchemaVersion {
			return tx.Commit(ctx)
		}
		if installed == 1 {
			if _, err := tx.Exec(ctx, upgradeV2); err != nil {
				return err
			}
			return tx.Commit(ctx)
		}
		if installed != 0 {
			return fmt.Errorf("%w: installed %d, expected %d", ErrSchemaVersion, installed, controlSchemaVersion)
		}
	}
	if _, err := tx.Exec(ctx, postgresSchema); err != nil {
		return err
	}
	if _, err := tx.Exec(ctx, upgradeV2); err != nil {
		return err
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

const saveAlertSQL = `
WITH occurrence AS (
    INSERT INTO opspilot_control.alerts AS previous (
        source, service, environment, version, fingerprint, name, severity, status,
        starts_at, starts_at_ns, ends_at, ends_at_ns
    )
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
    ON CONFLICT (source, service, environment, fingerprint, starts_at, starts_at_ns)
    DO UPDATE SET name = EXCLUDED.name, severity = EXCLUDED.severity, status = EXCLUDED.status,
        ends_at = EXCLUDED.ends_at, ends_at_ns = EXCLUDED.ends_at_ns, updated_at = clock_timestamp()
    WHERE previous.status = 'firing'
    RETURNING id, status, name, severity, ends_at, ends_at_ns
)
INSERT INTO opspilot_control.incident_jobs (alert_id, trigger_name, trigger_severity, trigger_ends_at, trigger_ends_at_ns)
SELECT id, name, severity, ends_at, ends_at_ns FROM occurrence
WHERE status = 'firing'
ON CONFLICT (alert_id) DO NOTHING
`

func (s *PostgresStore) SaveAlerts(ctx context.Context, scope Scope, alerts []Alert) error {
	// Lock occurrences in a consistent order across overlapping batches. Keep
	// the sender's order when the batch contains updates for the same occurrence.
	ordered := slices.Clone(alerts)
	slices.SortStableFunc(ordered, func(a, b Alert) int {
		if a.Fingerprint != b.Fingerprint {
			return strings.Compare(a.Fingerprint, b.Fingerprint)
		}
		return a.StartsAt.Compare(b.StartsAt)
	})

	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return err
	}
	defer tx.Rollback(ctx)
	for _, alert := range ordered {
		startsAt, startsAtNS := timeParts(alert.StartsAt)
		var endsAt *time.Time
		var endsAtNS *int16
		if alert.EndsAt != nil {
			at, ns := timeParts(*alert.EndsAt)
			endsAt, endsAtNS = &at, &ns
		}
		if _, err := tx.Exec(ctx, saveAlertSQL,
			scope.Source, scope.Service, scope.Environment, scope.Version,
			alert.Fingerprint, alert.Name, alert.Severity, alert.Status,
			startsAt, startsAtNS, endsAt, endsAtNS); err != nil {
			return fmt.Errorf("persist alert batch: %w", err)
		}
	}
	return tx.Commit(ctx)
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

const claimJobSQL = `
WITH next_job AS (
    SELECT job.id
    FROM opspilot_control.incident_jobs AS job
    JOIN opspilot_control.alerts AS alert ON alert.id = job.alert_id
    WHERE alert.source = $1 AND alert.service = $2 AND alert.environment = $3
        AND ((job.state = 'pending' AND job.available_at <= statement_timestamp())
          OR (job.state = 'running' AND job.lease_expires_at <= statement_timestamp()))
    ORDER BY CASE WHEN job.state = 'pending' THEN job.available_at ELSE job.lease_expires_at END, job.id
    LIMIT 1 FOR UPDATE OF job SKIP LOCKED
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
       leased.trigger_name, leased.trigger_severity
FROM leased JOIN opspilot_control.alerts AS alert ON alert.id = leased.alert_id
`

func (s *PostgresStore) Claim(ctx context.Context, scope Scope, lease time.Duration) (*Job, error) {
	if lease < time.Microsecond {
		return nil, errors.New("job lease must be at least one microsecond")
	}
	// A firing accepted before a resolution still dispatches its historical
	// incident. Always dispatch the original firing payload, even after a retry.
	job := Job{Alert: Alert{Status: "firing"}}
	var startsAtNS int16
	var endsAtNS *int16
	err := s.pool.QueryRow(ctx, claimJobSQL, scope.Source, scope.Service, scope.Environment, lease.Microseconds()).Scan(
		&job.ID, &job.LeaseToken, &job.Attempt,
		&job.Scope.Source, &job.Scope.Service, &job.Scope.Environment, &job.Scope.Version, &job.Alert.Fingerprint,
		&job.Alert.StartsAt, &startsAtNS, &job.Alert.EndsAt, &endsAtNS, &job.Alert.Name, &job.Alert.Severity,
	)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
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
	tag, err := s.pool.Exec(ctx, `
		UPDATE opspilot_control.incident_jobs
		SET state = $3, last_error = left($4, 240), available_at = COALESCE($5, available_at),
		    lease_token = NULL, lease_expires_at = NULL, updated_at = clock_timestamp()
		WHERE id = $1::text::uuid AND lease_token = $2::text::uuid
		    AND state = 'running' AND lease_expires_at > clock_timestamp()
	`, id, leaseToken, state, reason, retryAt)
	if err != nil {
		return err
	}
	if tag.RowsAffected() == 0 {
		return ErrLeaseLost
	}
	return nil
}

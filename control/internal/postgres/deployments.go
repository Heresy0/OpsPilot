package postgres

import (
	"context"
	"time"

	"opspilot/control/internal/intake"
)

func (s *Store) PutDeployment(ctx context.Context, source string, deployment intake.Deployment) error {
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
		return intake.ErrDeploymentConflict
	}
	return nil
}

func (s *Store) ListDeployments(ctx context.Context, source, service, environment string, start, end time.Time) ([]intake.Deployment, error) {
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

	deployments := make([]intake.Deployment, 0, 10)
	for rows.Next() {
		deployment := intake.Deployment{Service: service, Environment: environment}
		var ns int16
		if err := rows.Scan(&deployment.ID, &deployment.Version, &deployment.OccurredAt, &ns, &deployment.URL); err != nil {
			return nil, err
		}
		deployment.OccurredAt = deployment.OccurredAt.UTC().Add(time.Duration(ns))
		deployments = append(deployments, deployment)
	}
	return deployments, rows.Err()
}

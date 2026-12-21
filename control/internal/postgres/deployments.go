package postgres

import (
	"context"
	"time"

	"opspilot/control/internal/intake"
	"opspilot/control/internal/postgres/db"
)

func (s *Store) PutDeployment(ctx context.Context, source string, deployment intake.Deployment) error {
	at, ns := timeParts(deployment.OccurredAt)
	params := db.InsertDeploymentParams{
		Source: source, Service: deployment.Service, Environment: deployment.Environment,
		DeploymentID: deployment.ID, Version: deployment.Version, URL: deployment.URL,
		OccurredAt: at, OccurredAtNS: ns,
	}
	q := db.New(s.pool)
	inserted, err := q.InsertDeployment(ctx, params)
	if err != nil || inserted == 1 {
		return err
	}

	// 并发插入可能刚刚提交，用新语句核对同一 ID 的原始内容。
	same, err := q.DeploymentMatches(ctx, db.DeploymentMatchesParams(params))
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
	rows, err := db.New(s.pool).ListDeployments(ctx, db.ListDeploymentsParams{
		Source: source, Service: service, Environment: environment,
		StartAt: startAt, StartNS: startNS, EndAt: endAt, EndNS: endNS,
	})
	if err != nil {
		return nil, err
	}

	deployments := make([]intake.Deployment, len(rows))
	for i, row := range rows {
		deployments[i] = intake.Deployment{
			ID: row.DeploymentID, Service: service, Environment: environment,
			Version: row.Version, URL: row.URL,
			OccurredAt: timestamp(row.OccurredAt, row.OccurredAtNS),
		}
	}
	return deployments, nil
}

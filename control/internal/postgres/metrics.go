package postgres

import (
	"context"

	"opspilot/control/internal/metrics"
)

func (s *Store) Metrics(ctx context.Context) (metrics.Database, error) {
	var db metrics.Database
	err := s.pool.QueryRow(ctx, `SELECT
            greatest(0,extract(epoch FROM now()-min(created_at) FILTER(WHERE state!='failed'))),
            count(*) FILTER(WHERE state!='failed'),count(*) FILTER(WHERE state='failed'),
            (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND wait_event_type='Lock')
            FROM opspilot_control.incident_jobs WHERE state IN ('pending','running','failed')`).Scan(&db.OldestSeconds, &db.Depth, &db.Failed, &db.WaitingLocks)
	if err != nil {
		return db, err
	}
	stats := s.pool.Stat()
	db.BusyConnections = stats.AcquiredConns()
	db.PoolWait = stats.EmptyAcquireWaitTime()
	return db, nil
}

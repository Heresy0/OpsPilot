package postgres

import (
	"context"

	"opspilot/control/internal/metrics"
	"opspilot/control/internal/postgres/db"
)

func (s *Store) Metrics(ctx context.Context) (metrics.Database, error) {
	row, err := db.New(s.pool).DispatchMetrics(ctx)
	if err != nil {
		return metrics.Database{}, err
	}
	stats := s.pool.Stat()
	return metrics.Database{
		OldestSeconds:   row.OldestSeconds,
		Depth:           row.Depth,
		Failed:          row.Failed,
		WaitingLocks:    int(row.WaitingLocks),
		BusyConnections: stats.AcquiredConns(),
		PoolWait:        stats.EmptyAcquireWaitTime(),
	}, nil
}

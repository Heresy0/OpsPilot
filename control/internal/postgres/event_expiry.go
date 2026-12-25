package postgres

import (
	"context"
	"log/slog"
	"time"

	"github.com/jackc/pgx/v5"

	"opspilot/control/internal/dispatch"
	"opspilot/control/internal/metrics"
	"opspilot/control/internal/routing"
)

const (
	expirySweepInterval = time.Second
	expiryQueryTimeout  = 3 * time.Second
	expiryBatchSize     = 64
)

const needsExpiry = `(e.sealed_at IS NULL OR (e.active_count>0 AND e.policy_snapshot->>'ticket_mode'='threshold'
    AND NOT EXISTS(SELECT FROM opspilot_control.incident_jobs j WHERE j.event_id=e.id)))`

// 先用一次查询筛选到期范围，再按路由加锁复核。关闭新归组后也要处理历史事件。
func (s *Store) dueScopes(ctx context.Context) ([]routing.Scope, error) {
	rows, err := s.pool.Query(ctx, `SELECT DISTINCT e.source,e.service,e.environment
        FROM opspilot_control.events e WHERE e.accept_until <= statement_timestamp() AND `+needsExpiry)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	due := map[[3]string]bool{}
	for rows.Next() {
		var k [3]string
		if err := rows.Scan(&k[0], &k[1], &k[2]); err != nil {
			return nil, err
		}
		due[k] = true
	}
	var scopes []routing.Scope
	for scope := range s.events {
		if due[[3]string{scope.Source, scope.Service, scope.Environment}] {
			scopes = append(scopes, scope)
		}
	}
	return scopes, rows.Err()
}

func (s *Store) sweep(ctx context.Context, scope routing.Scope) (int, error) {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return 0, err
	}
	defer tx.Rollback(ctx)
	b := eventBatch{scope: scope}
	if err = tx.QueryRow(ctx, "SELECT clock_timestamp()").Scan(&b.now); err != nil {
		return 0, err
	}
	rows, err := tx.Query(ctx, `SELECT e.id::text FROM opspilot_control.events e
        WHERE source=$1 AND service=$2 AND environment=$3 AND accept_until <= $4
          AND `+needsExpiry+`
        ORDER BY accept_until,id LIMIT $5 FOR UPDATE OF e SKIP LOCKED`,
		scope.Source, scope.Service, scope.Environment, b.now, expiryBatchSize)
	if err != nil {
		return 0, err
	}
	// 拿到事件锁后再读派发状态，锁等待期间人工建单可能已经提交。
	ids, err := pgx.CollectRows(rows, pgx.RowTo[string])
	if err != nil || len(ids) == 0 {
		return 0, err
	}
	rows, err = tx.Query(ctx, `SELECT `+eventColumns+` FROM opspilot_control.events e WHERE e.id=ANY($1::uuid[]) ORDER BY e.id`, ids)
	if err != nil {
		return 0, err
	}
	defer rows.Close()
	for rows.Next() {
		e, err := readEvent(rows)
		if err != nil {
			return 0, err
		}
		b.expire(e)
	}
	if err := rows.Err(); err != nil {
		return 0, err
	}
	return len(ids), b.commit(ctx, s, tx, b.now)
}

func (s *Store) SweepEvents(ctx context.Context) {
	ticker := time.NewTicker(expirySweepInterval)
	defer ticker.Stop()
	for {
		probe, stop := context.WithTimeout(ctx, expiryQueryTimeout)
		scopes, err := s.dueScopes(probe)
		stop()
		if err != nil && ctx.Err() == nil {
			metrics.StorageErrors.Add(1)
			slog.Warn("event expiry probe deferred", "error", dispatch.ErrorCode(err))
		}
		for _, scope := range scopes {
			run, cancel := context.WithTimeout(ctx, expiryQueryTimeout)
			for run.Err() == nil {
				n, err := s.sweep(run, scope)
				if err != nil && ctx.Err() == nil {
					metrics.StorageErrors.Add(1)
					slog.Warn("event expiry deferred", "error", dispatch.ErrorCode(err))
				}
				if err != nil || n < expiryBatchSize {
					break
				}
			}
			cancel()
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

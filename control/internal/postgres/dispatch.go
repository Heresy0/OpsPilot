package postgres

import (
	"context"
	"errors"
	"time"

	"github.com/jackc/pgx/v5"

	"opspilot/control/internal/dispatch"
	"opspilot/control/internal/intake"
	"opspilot/control/internal/postgres/db"
	"opspilot/control/internal/routing"
)

func (s *Store) Claim(ctx context.Context, scope routing.Scope, lease time.Duration) (*dispatch.Job, error) {
	if lease < time.Microsecond {
		return nil, errors.New("job lease must be at least one microsecond")
	}
	row, err := db.New(s.pool).ClaimJob(ctx, scope.Source, scope.Service, scope.Environment, lease.Microseconds())
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return dispatchJob(row), nil
}

// 即使告警已恢复或服务已升级，重试也要交付首次触发时的载荷。
func dispatchJob(row db.ClaimJobRow) *dispatch.Job {
	return &dispatch.Job{
		ID:         row.ID,
		LeaseToken: row.LeaseToken,
		Attempt:    int(row.Attempt),
		Wait:       time.Duration(row.AgeSeconds * float64(time.Second)),
		Scope: routing.Scope{
			Source: row.Source, Service: row.Service, Environment: row.Environment, Version: row.Version,
		},
		Alert: intake.Alert{
			Status:      "firing",
			Name:        row.TriggerName,
			Severity:    row.TriggerSeverity,
			Fingerprint: row.Fingerprint,
			StartsAt:    timestamp(row.StartsAt, row.StartsAtNS),
			EndsAt:      optionalTimestamp(row.TriggerEndsAt, row.TriggerEndsAtNS),
		},
		EventReference: dispatch.EventReference{
			EventID:       row.EventID,
			EventRevision: row.EventRevision,
			TicketReason:  row.TicketReason,
		},
	}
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
	found, err := db.New(s.pool).FinishJob(ctx, db.FinishJobParams{
		ID: id, LeaseToken: leaseToken, State: state, Reason: reason, RetryAt: retryAt,
	})
	if err != nil {
		return err
	}
	if !found {
		return dispatch.ErrLeaseLost
	}
	return nil
}

func (s *Store) Dispatchable(ctx context.Context, scope routing.Scope) (bool, error) {
	return db.New(s.pool).Dispatchable(ctx, scope.Source, scope.Service, scope.Environment)
}

func (s *Store) Backlogs(ctx context.Context) (map[[3]string]int64, error) {
	rows, err := db.New(s.pool).Backlogs(ctx)
	if err != nil {
		return nil, err
	}
	out := make(map[[3]string]int64, len(rows))
	for _, row := range rows {
		out[[3]string{row.Source, row.Service, row.Environment}] = row.Depth
	}
	return out, nil
}

func (s *Store) Retry(ctx context.Context, scope routing.Scope, id, actor, reason string) (bool, error) {
	count, err := db.New(s.pool).RetryJob(ctx, db.RetryJobParams{
		AlertID: id, Source: scope.Source, Service: scope.Service, Environment: scope.Environment,
		Actor: actor, Reason: reason,
	})
	if err != nil {
		return false, err
	}
	queued := count == 1
	if queued && s.Wake != nil {
		s.Wake(scope, 1)
	}
	return queued, nil
}

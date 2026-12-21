// Package dispatch 按服务领取带租约的任务，向 Python 建单接口交付并核对回执。
package dispatch

import (
	"context"
	"errors"
	"log/slog"
	"time"

	"github.com/jackc/pgx/v5/pgconn"

	"opspilot/control/internal/metrics"
	"opspilot/control/internal/routing"
)

type Store interface {
	Claim(context.Context, routing.Scope, time.Duration) (*Job, error)
	Complete(context.Context, string, string) error
	Fail(context.Context, string, string, string, *time.Time) error
}

var ErrLeaseLost = errors.New("job lease expired or no longer belongs to this worker")

var ErrNoWork = errors.New("no dispatchable jobs")

func claimNext(ctx context.Context, store Store, scope routing.Scope, gate Gate) (*Job, time.Duration, error) {
	if gate != nil {
		wait, err := gate.Permit(ctx, scope)
		if errors.Is(err, ErrNoWork) {
			return nil, 0, nil
		}
		if wait > 0 || err != nil {
			return nil, wait, err
		}
	}
	claimCtx, cancelClaim := context.WithTimeout(ctx, 5*time.Second)
	job, err := store.Claim(claimCtx, scope, 45*time.Second)
	cancelClaim()
	if err != nil {
		metrics.StorageErrors.Add(1)
		return nil, 0, err
	}
	return job, 0, nil
}

func dispatchClaimed(ctx context.Context, store Store, job *Job, bridge Client) error {
	metrics.WaitLatency.Observe(job.Wait)
	if job.Attempt > 1 {
		metrics.Retries.Add(1)
	}
	metrics.InFlight.Add(1)
	defer metrics.InFlight.Add(-1)
	start := time.Now()
	reason, permanent := bridge.Deliver(ctx, *job)
	metrics.DeliveryLatency.Observe(time.Since(start))
	metrics.Deliveries.Add(1)
	if reason != "" {
		metrics.Rejected.Add(1)
		if permanent {
			metrics.PermanentFailures.Add(1)
		}
		if reason == "BRIDGE_UNAVAILABLE" || reason == "BRIDGE_RECEIPT_INVALID" {
			metrics.MissingReceipts.Add(1)
		}
	}
	if err := ctx.Err(); err != nil {
		// Let the lease expire if shutdown interrupted an in-flight request.
		return err
	}
	updateCtx, cancelUpdate := context.WithTimeout(ctx, 5*time.Second)
	defer cancelUpdate()
	if reason == "" {
		err := store.Complete(updateCtx, job.ID, job.LeaseToken)
		if err == nil {
			metrics.Delivered.Add(1)
		} else {
			metrics.StorageErrors.Add(1)
		}
		return err
	}
	var retryAt *time.Time
	if !permanent {
		next := time.Now().Add(time.Second * time.Duration(1<<clampAttempt(job.Attempt)))
		retryAt = &next
	}
	if err := store.Fail(updateCtx, job.ID, job.LeaseToken, reason, retryAt); err != nil {
		metrics.StorageErrors.Add(1)
		return err
	}
	slog.Warn("incident dispatch deferred or rejected", "job_id", job.ID, "reason", reason, "permanent", permanent)
	return nil
}

func clampAttempt(attempt int) int {
	return min(max(attempt, 0), 6)
}

// Log only a stable error class, never the DSN or raw database text.
func ErrorCode(err error) string {
	var pg *pgconn.PgError
	switch {
	case errors.As(err, &pg):
		return pg.Code
	case errors.Is(err, context.DeadlineExceeded):
		return "DEADLINE"
	case errors.Is(err, ErrLeaseLost):
		return "LEASE_LOST"
	case pgconn.Timeout(err):
		return "TIMEOUT"
	default:
		return "STORAGE_UNAVAILABLE"
	}
}

func RunRoute(ctx context.Context, store Store, route routing.Route, gate Gate) {
	scope, bridge := route.Scope, NewClient(route)
	for ctx.Err() == nil {
		job, delay, err := claimNext(ctx, store, scope, gate)
		if job != nil {
			err = dispatchClaimed(ctx, store, job, bridge)
		}
		if err != nil && !errors.Is(err, context.Canceled) {
			slog.Warn("incident dispatch storage operation failed", "code", ErrorCode(err))
		}
		if job != nil && err == nil {
			continue
		}
		if delay <= 0 || err != nil {
			delay = time.Second
		}
		timer := time.NewTimer(delay)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
	}
}

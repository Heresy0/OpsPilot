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
	var err error
	if reason == "" {
		err = store.Complete(updateCtx, job.ID, job.LeaseToken)
	} else {
		err = store.Fail(updateCtx, job.ID, job.LeaseToken, reason, retryTime(job.Attempt, permanent))
	}
	if err != nil {
		metrics.StorageErrors.Add(1)
	} else if reason == "" {
		metrics.Delivered.Add(1)
	} else {
		slog.Warn("incident dispatch deferred or rejected", "job_id", job.ID, "reason", reason, "permanent", permanent)
	}
	return err
}

// 永久失败只能人工重试。临时失败按尝试次数退避，最多等待 64 秒。
func retryTime(attempt int, permanent bool) *time.Time {
	if permanent {
		return nil
	}
	delay := time.Second << min(max(attempt, 0), 6)
	return new(time.Now().Add(delay))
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

package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"time"

	"github.com/jackc/pgx/v5/pgconn"
)

type dispatchStore interface {
	Claim(context.Context, Scope, time.Duration) (*Job, error)
	Complete(context.Context, string, string) error
	Fail(context.Context, string, string, string, *time.Time) error
}

type eventReference struct {
	EventID       string `json:"event_id,omitempty"`
	EventRevision int64  `json:"event_revision,omitempty"`
	TicketReason  string `json:"ticket_reason,omitempty"`
}

type bridgeIncident struct {
	eventReference
	Service        string    `json:"service"`
	Environment    string    `json:"environment"`
	ServiceVersion string    `json:"service_version"`
	AlertName      string    `json:"alertname"`
	Fingerprint    string    `json:"fingerprint"`
	StartsAt       time.Time `json:"starts_at"`
	Severity       string    `json:"severity"`
}

type bridgeClient struct {
	origin, token string
	http          *http.Client
}

func newBridgeClient(cfg config) bridgeClient {
	return bridgeClient{origin: cfg.bridgeURL, token: cfg.bridgeToken, http: &http.Client{
		Timeout: 10 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}}
}

// A successful response proves that Python committed this exact incident ID.
func (b bridgeClient) deliver(ctx context.Context, job Job) (reason string, permanent bool) {
	body, err := json.Marshal(bridgeIncident{
		eventReference: job.eventReference,
		Service:        job.Scope.Service, Environment: job.Scope.Environment, ServiceVersion: job.Scope.Version,
		AlertName: job.Alert.Name, Fingerprint: job.Alert.Fingerprint,
		StartsAt: job.Alert.StartsAt, Severity: job.Alert.Severity,
	})
	if err != nil {
		return "BRIDGE_PAYLOAD_INVALID", true
	}
	request, err := http.NewRequestWithContext(ctx, http.MethodPut, b.origin+"/internal/v1/alert-incidents/"+job.ID, bytes.NewReader(body))
	if err != nil {
		return "BRIDGE_REQUEST_INVALID", true
	}
	request.Header.Set("Authorization", "Bearer "+b.token)
	request.Header.Set("Content-Type", "application/json")
	response, err := b.http.Do(request)
	if err != nil {
		return "BRIDGE_UNAVAILABLE", false
	}
	defer response.Body.Close()

	switch response.StatusCode {
	case http.StatusOK:
		var result struct {
			IncidentID string `json:"incident_id"`
		}
		data, readErr := io.ReadAll(io.LimitReader(response.Body, 4097))
		if readErr != nil || len(data) > 4096 || json.Unmarshal(data, &result) != nil || result.IncidentID != job.ID {
			return "BRIDGE_RECEIPT_INVALID", false
		}
		return "", false
	case http.StatusConflict:
		return "BRIDGE_ID_CONFLICT", true
	case http.StatusBadRequest, http.StatusUnprocessableEntity:
		return "BRIDGE_PAYLOAD_REJECTED", true
	case http.StatusUnauthorized, http.StatusForbidden, http.StatusNotFound:
		return "BRIDGE_SCOPE_UNAVAILABLE", false
	default:
		return "BRIDGE_UNAVAILABLE", false
	}
}

func claimNext(ctx context.Context, store dispatchStore, scope Scope, gate dispatchGate) (*Job, time.Duration, error) {
	if gate != nil {
		wait, err := gate.permit(ctx, scope)
		if errors.Is(err, errNoWork) {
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
		storageErrors.Add(1)
		return nil, 0, err
	}
	return job, 0, nil
}

func dispatchClaimed(ctx context.Context, store dispatchStore, job *Job, bridge bridgeClient) error {
	waitLatency.observe(job.Wait)
	if job.Attempt > 1 {
		retries.Add(1)
	}
	inFlight.Add(1)
	defer inFlight.Add(-1)
	start := time.Now()
	reason, permanent := bridge.deliver(ctx, *job)
	deliveryLatency.observe(time.Since(start))
	deliveries.Add(1)
	if reason != "" {
		rejected.Add(1)
		if permanent {
			permanentFailures.Add(1)
		}
		if reason == "BRIDGE_UNAVAILABLE" || reason == "BRIDGE_RECEIPT_INVALID" {
			missingReceipts.Add(1)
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
			delivered.Add(1)
		} else {
			storageErrors.Add(1)
		}
		return err
	}
	var retryAt *time.Time
	if !permanent {
		next := time.Now().Add(time.Second * time.Duration(1<<clampAttempt(job.Attempt)))
		retryAt = &next
	}
	if err := store.Fail(updateCtx, job.ID, job.LeaseToken, reason, retryAt); err != nil {
		storageErrors.Add(1)
		return err
	}
	slog.Warn("incident dispatch deferred or rejected", "job_id", job.ID, "reason", reason, "permanent", permanent)
	return nil
}

func clampAttempt(attempt int) int {
	return min(max(attempt, 0), 6)
}

// Log only a stable error class, never the DSN or raw database text.
func dispatchError(err error) string {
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

func dispatchLoop(ctx context.Context, store dispatchStore, scope Scope, bridge bridgeClient, gate dispatchGate) {
	for ctx.Err() == nil {
		job, delay, err := claimNext(ctx, store, scope, gate)
		if job != nil {
			err = dispatchClaimed(ctx, store, job, bridge)
		}
		if err != nil && !errors.Is(err, context.Canceled) {
			slog.Warn("incident dispatch storage operation failed", "code", dispatchError(err))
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

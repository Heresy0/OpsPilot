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
)

type dispatchStore interface {
	Claim(context.Context, Scope, time.Duration) (*Job, error)
	Complete(context.Context, string, string) error
	Fail(context.Context, string, string, string, *time.Time) error
}

type bridgeIncident struct {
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
		Service: job.Scope.Service, Environment: job.Scope.Environment, ServiceVersion: job.Scope.Version,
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

func dispatchOne(ctx context.Context, store dispatchStore, scope Scope, bridge bridgeClient) (bool, error) {
	claimCtx, cancelClaim := context.WithTimeout(ctx, 5*time.Second)
	job, err := store.Claim(claimCtx, scope, 45*time.Second)
	cancelClaim()
	if err != nil || job == nil {
		return false, err
	}
	reason, permanent := bridge.deliver(ctx, *job)
	deliveries.Add(1)
	if reason != "" {
		rejected.Add(1)
	}
	if err := ctx.Err(); err != nil {
		// Let the lease expire if shutdown interrupted an in-flight request.
		return false, err
	}
	updateCtx, cancelUpdate := context.WithTimeout(ctx, 5*time.Second)
	defer cancelUpdate()
	if reason == "" {
		return true, store.Complete(updateCtx, job.ID, job.LeaseToken)
	}
	var retryAt *time.Time
	if !permanent {
		next := time.Now().Add(time.Second * time.Duration(1<<clampAttempt(job.Attempt)))
		retryAt = &next
	}
	if err := store.Fail(updateCtx, job.ID, job.LeaseToken, reason, retryAt); err != nil {
		return false, err
	}
	slog.Warn("incident dispatch deferred or rejected", "job_id", job.ID, "reason", reason, "permanent", permanent)
	return true, nil
}

func clampAttempt(attempt int) int {
	return min(max(attempt, 0), 6)
}

func dispatchLoop(ctx context.Context, store dispatchStore, scope Scope, bridge bridgeClient) {
	for ctx.Err() == nil {
		didWork, err := dispatchOne(ctx, store, scope, bridge)
		if err != nil && !errors.Is(err, context.Canceled) {
			slog.Warn("incident dispatch storage operation failed")
		}
		if didWork && err == nil {
			continue
		}
		timer := time.NewTimer(time.Second)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
	}
}

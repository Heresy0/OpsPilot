package dispatch

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"time"

	"opspilot/control/internal/intake"
	"opspilot/control/internal/routing"
)

const (
	deliveryTimeout   = 10 * time.Second
	maxReceiptBytes   = 4 << 10
	bridgeUnavailable = "BRIDGE_UNAVAILABLE"
	invalidReceipt    = "BRIDGE_RECEIPT_INVALID"
)

type EventReference struct {
	EventID       string `json:"event_id,omitempty"`
	EventRevision int64  `json:"event_revision,omitempty"`
	TicketReason  string `json:"ticket_reason,omitempty"`
}

type Payload struct {
	EventReference
	Service        string    `json:"service"`
	Environment    string    `json:"environment"`
	ServiceVersion string    `json:"service_version"`
	AlertName      string    `json:"alertname"`
	Fingerprint    string    `json:"fingerprint"`
	StartsAt       time.Time `json:"starts_at"`
	Severity       string    `json:"severity"`
}

type Client struct {
	origin, token string
	http          *http.Client
}

func NewClient(cfg routing.Route) Client {
	return Client{
		origin: cfg.BridgeURL,
		token:  cfg.BridgeToken,
		http: &http.Client{
			Timeout: deliveryTimeout,
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
	}
}

// Deliver 仅在 Python 返回的工单 ID 与本次派发 ID 一致时确认交付。
func (b Client) Deliver(ctx context.Context, job Job) (reason string, permanent bool) {
	body, err := json.Marshal(Payload{
		EventReference: job.EventReference,
		Service:        job.Scope.Service,
		Environment:    job.Scope.Environment,
		ServiceVersion: job.Scope.Version,
		AlertName:      job.Alert.Name,
		Fingerprint:    job.Alert.Fingerprint,
		StartsAt:       job.Alert.StartsAt,
		Severity:       job.Alert.Severity,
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
		return bridgeUnavailable, false
	}
	defer response.Body.Close()

	switch response.StatusCode {
	case http.StatusOK:
		var result struct {
			IncidentID string `json:"incident_id"`
		}
		// 多读一个字节，区分刚好达到上限的回执和被截断的回执。
		data, err := io.ReadAll(io.LimitReader(response.Body, maxReceiptBytes+1))
		if err != nil || len(data) > maxReceiptBytes {
			return invalidReceipt, false
		}
		if err := json.Unmarshal(data, &result); err != nil || result.IncidentID != job.ID {
			return invalidReceipt, false
		}
		return "", false
	case http.StatusConflict:
		return "BRIDGE_ID_CONFLICT", true
	case http.StatusBadRequest, http.StatusUnprocessableEntity:
		return "BRIDGE_PAYLOAD_REJECTED", true
	case http.StatusUnauthorized, http.StatusForbidden, http.StatusNotFound:
		return "BRIDGE_SCOPE_UNAVAILABLE", false
	default:
		return bridgeUnavailable, false
	}
}

type Job struct {
	EventReference
	ID, LeaseToken string
	Alert          intake.Alert
	Scope          routing.Scope
	Attempt        int
	Wait           time.Duration
}

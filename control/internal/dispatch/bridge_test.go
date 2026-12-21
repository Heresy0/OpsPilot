package dispatch

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	"opspilot/control/internal/intake"
	"opspilot/control/internal/testkit"
)

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestBridgeRetryKeepsIdentityAndRequiresMatchingReceipt(t *testing.T) {
	cfg := testkit.Route()
	bridge := NewClient(cfg)
	job := Job{ID: "5afe5c70-8052-44b2-aa89-5dd0b4913be0", Scope: cfg.Scope, Alert: intake.Alert{
		Name: cfg.AlertName, Fingerprint: "abcdef", StartsAt: time.Date(2026, 12, 11, 1, 0, 0, 0, time.UTC),
		Severity: "high",
	}}
	var payloads []string
	bridge.http.Transport = roundTripFunc(func(r *http.Request) (*http.Response, error) {
		body, err := io.ReadAll(r.Body)
		if err != nil {
			t.Fatal(err)
		}
		payloads = append(payloads, string(body))
		if r.Method != http.MethodPut || r.URL.Path != "/internal/v1/alert-incidents/"+job.ID ||
			r.Header.Get("Authorization") != "Bearer bridge-test" {
			t.Fatalf("unexpected bridge request: %s %s", r.Method, r.URL.Path)
		}
		if len(payloads) == 1 {
			return nil, io.ErrUnexpectedEOF
		}
		result := `{"incident_id":"elsewhere"}`
		if len(payloads) == 3 {
			result = `{"incident_id":"` + job.ID + `"}`
		}
		return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(strings.NewReader(result))}, nil
	})
	for _, want := range []string{"BRIDGE_UNAVAILABLE", "BRIDGE_RECEIPT_INVALID", ""} {
		if reason, permanent := bridge.Deliver(context.Background(), job); reason != want || permanent {
			t.Fatalf("reason %q, permanent %t, want %q", reason, permanent, want)
		}
	}
	if payloads[0] != payloads[1] || payloads[1] != payloads[2] {
		t.Fatal("retry changed the Python request")
	}
	var body Payload
	if err := json.Unmarshal([]byte(payloads[0]), &body); err != nil || body.Service != cfg.Scope.Service ||
		body.ServiceVersion != "v1" || body.Fingerprint != "abcdef" {
		t.Fatalf("unexpected Python request: %v %+v", err, body)
	}
}

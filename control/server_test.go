package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

type intakeStub struct {
	alerts      []Alert
	scope       Scope
	deployment  Deployment
	listedScope Scope
	alertFilter AlertFilter
	start, end  time.Time
	err         error
}

func (s *intakeStub) Ready(context.Context) error { return s.err }
func (s *intakeStub) ListAlerts(_ context.Context, scope Scope, filter AlertFilter) (AlertPage, error) {
	s.listedScope, s.alertFilter = scope, filter
	return AlertPage{Items: []AlertRecord{}}, s.err
}
func (s *intakeStub) SaveAlerts(_ context.Context, scope Scope, alerts []Alert) error {
	s.scope, s.alerts = scope, alerts
	return s.err
}
func (s *intakeStub) PutDeployment(_ context.Context, _ string, deployment Deployment) error {
	s.deployment = deployment
	return s.err
}
func (s *intakeStub) ListDeployments(_ context.Context, source, service, env string, start, end time.Time) ([]Deployment, error) {
	s.listedScope = Scope{Source: source, Service: service, Environment: env}
	s.start, s.end = start, end
	return nil, s.err
}

func testConfig() config {
	return config{
		bridgeURL: "https://bridge.example.invalid", bridgeToken: "bridge-test",
		alertToken: "alert-test", deployToken: "deploy-test", readToken: "read-test",
		labelService: "routed-index-worker", labelEnv: "tokyo", alertName: "IndexingWorkerUnavailable",
		scope: Scope{Source: "tokyo-test", Service: "sopilot-tokyo", Environment: "production", Version: "v1"},
	}
}

func perform(handler http.Handler, method, path, token, body string) *httptest.ResponseRecorder {
	out := httptest.NewRecorder()
	req := httptest.NewRequest(method, path, strings.NewReader(body))
	req.Header.Set("Authorization", "Bearer "+token)
	handler.ServeHTTP(out, req)
	return out
}

func TestAlertIntakeChecksLabelsAndCommitsBeforeAck(t *testing.T) {
	cfg := testConfig()
	store := &intakeStub{}
	handler := api(cfg, store)
	const path = "/api/v1/webhooks/alertmanager"
	body := `{"groupKey":"example","truncatedAlerts":0,"alerts":[
		{"status":"firing","labels":{"service":"someone-else","environment":"tokyo","alertname":"IndexingWorkerUnavailable"}},
		{"status":"firing","labels":{"service":"routed-index-worker","environment":"tokyo","alertname":"IndexingWorkerUnavailable","severity":"warning"},"fingerprint":"abcdef","startsAt":"2026-12-11T09:00:00+08:00","endsAt":"2026-12-11T10:00:00+08:00"},
		{"status":"resolved","labels":{"service":"routed-index-worker","environment":"tokyo","alertname":"IndexingWorkerUnavailable"},"fingerprint":"abc123","startsAt":"2026-12-11T09:00:00+08:00","endsAt":"2026-12-11T09:05:00+08:00"}]}`
	if got := perform(handler, "POST", path, cfg.deployToken, body); got.Code != http.StatusUnauthorized || store.alerts != nil {
		t.Fatalf("wrong token result: %d", got.Code)
	}
	got := perform(handler, "POST", path, cfg.alertToken, body)
	if got.Code != http.StatusAccepted || len(store.alerts) != 2 || store.scope != cfg.scope ||
		store.alerts[0].Severity != "medium" || store.alerts[0].StartsAt.Hour() != 1 ||
		store.alerts[0].EndsAt != nil || store.alerts[1].EndsAt == nil {
		t.Fatalf("unexpected normalization (%d): %+v", got.Code, store.alerts)
	}
	store.err = errors.New("database unavailable")
	if got := perform(handler, "POST", path, cfg.alertToken, body); got.Code != http.StatusServiceUnavailable {
		t.Fatalf("failed commit got %d", got.Code)
	}
}

func TestAlertIntakeUsesAllowedJobsOnlyWithoutServiceLabel(t *testing.T) {
	const path = "/api/v1/webhooks/alertmanager"
	for _, tc := range []struct {
		name, labels    string
		disableFallback bool
		accepted        int
	}{
		{"Tokyo API job", `"job":"tokyo-api"`, false, 1},
		{"Tokyo index worker job", `"job":"tokyo-index-worker"`, false, 1},
		{"other job", `"job":"tokyo-index-worker-other"`, false, 0},
		{"no job", `"severity":"warning"`, false, 0},
		{"explicit other service", `"job":"tokyo-api","service":"other"`, false, 0},
		{"explicit empty service", `"job":"tokyo-api","service":""`, false, 0},
		{"explicit allowed service", `"job":"other","service":"routed-index-worker"`, false, 1},
		{"fallback disabled", `"job":"tokyo-api"`, true, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := testConfig()
			if !tc.disableFallback {
				cfg.labelJobs = map[string]struct{}{"tokyo-api": {}, "tokyo-index-worker": {}}
			}
			store := &intakeStub{}
			body := `{"alerts":[{"status":"firing","labels":{"environment":"tokyo","alertname":"IndexingWorkerUnavailable",` +
				tc.labels + `},"fingerprint":"abcdef","startsAt":"2026-12-11T01:00:00Z"}]}`
			got := perform(api(cfg, store), "POST", path, cfg.alertToken, body)
			var counts map[string]int
			if err := json.Unmarshal(got.Body.Bytes(), &counts); err != nil || got.Code != http.StatusAccepted ||
				counts["accepted"] != tc.accepted || counts["ignored"] != 1-tc.accepted ||
				store.scope != cfg.scope || len(store.alerts) != tc.accepted {
				t.Fatalf("unexpected intake result: %d %s, %+v", got.Code, got.Body.String(), store.alerts)
			}
		})
	}
}

func TestLoadConfigValidatesOptionalAlertJobs(t *testing.T) {
	for key, value := range map[string]string{
		"OPSPILOT_CONTROL_ADDR":            "127.0.0.1:8091",
		"OPSPILOT_CONTROL_DSN":             "postgres://db.example.invalid/control",
		"OPSPILOT_BRIDGE_URL":              "https://bridge.example.invalid",
		"OPSPILOT_BRIDGE_TOKEN":            strings.Repeat("b", 32),
		"OPSPILOT_ALERT_TOKEN":             strings.Repeat("a", 32),
		"OPSPILOT_DEPLOYMENT_TOKEN":        strings.Repeat("d", 32),
		"OPSPILOT_DEPLOYMENT_READ_TOKEN":   strings.Repeat("r", 32),
		"OPSPILOT_SOURCE_ID":               "tokyo-test",
		"OPSPILOT_SERVICE":                 "sopilot-tokyo",
		"OPSPILOT_ENVIRONMENT":             "production",
		"OPSPILOT_SERVICE_VERSION":         "v1",
		"OPSPILOT_ALERT_LABEL_SERVICE":     "routed-index-worker",
		"OPSPILOT_ALERT_LABEL_ENVIRONMENT": "tokyo",
		"OPSPILOT_ALERT_NAME":              "IndexingWorkerUnavailable",
	} {
		t.Setenv(key, value)
	}
	t.Setenv("OPSPILOT_ALERT_READ_TOKEN", strings.Repeat("r", 32))
	if _, err := loadConfig(); err == nil {
		t.Fatal("the alert reader cannot reuse a deployment token")
	}
	t.Setenv("OPSPILOT_ALERT_READ_TOKEN", strings.Repeat("v", 32))
	t.Setenv("OPSPILOT_ADDITIONAL_ALERT_NAMES", "QueueHigh,")
	if _, err := loadConfig(); err == nil {
		t.Fatal("expected invalid empty rule name")
	}
	t.Setenv("OPSPILOT_ADDITIONAL_ALERT_NAMES", "QueueHigh, WorkerSlow")
	multi, err := loadConfig()
	if err != nil || len(multi.additionalAlertNames) != 2 {
		t.Fatalf("additional names: %v", err)
	}
	store := &intakeStub{}
	batch := `{"alerts":[
		{"status":"firing","labels":{"alertname":"QueueHigh","service":"routed-index-worker","environment":"tokyo"},"fingerprint":"queue","startsAt":"2026-12-12T00:00:00Z"},
		{"status":"firing","labels":{"alertname":"QueueHighOther","service":"routed-index-worker","environment":"tokyo"}},
		{"status":"firing","labels":{"alertname":"WorkerSlow","service":"other","environment":"tokyo"}}
	]}`
	response := perform(api(multi, store), "POST", "/api/v1/webhooks/alertmanager", multi.alertToken, batch)
	if response.Code != 202 || len(store.alerts) != 1 || store.alerts[0].Name != "QueueHigh" {
		t.Fatalf("expected exact match with original name: %s %+v", response.Body, store.alerts)
	}
	const key = "OPSPILOT_ALERT_LABEL_JOBS"
	t.Setenv(key, "tokyo-api, tokyo-index-worker")
	cfg, err := loadConfig()
	if err != nil || len(cfg.labelJobs) != 2 {
		t.Fatalf("expected two allowed jobs, got %d (%v)", len(cfg.labelJobs), err)
	}
	for _, job := range []string{"tokyo-api", "tokyo-index-worker"} {
		if _, ok := cfg.labelJobs[job]; !ok {
			t.Fatalf("missing configured job %q", job)
		}
	}
	t.Setenv(key, "")
	if cfg, err := loadConfig(); err != nil || len(cfg.labelJobs) != 0 {
		t.Fatalf("expected fallback disabled, got %d jobs (%v)", len(cfg.labelJobs), err)
	}
	for _, value := range []string{"tokyo-api,", "tokyo-api,\ntokyo-index-worker", strings.Repeat("x", 81)} {
		t.Setenv(key, value)
		if _, err := loadConfig(); err == nil || !strings.Contains(err.Error(), key) {
			t.Fatal("expected invalid alert job configuration")
		}
	}
}

func TestAlertListAuthorizationAndFilters(t *testing.T) {
	const path = "/internal/v1/alerts?source=tokyo-test&service=sopilot-tokyo&environment=production"
	cfg, store := testConfig(), &intakeStub{}
	if got := perform(api(cfg, store), "GET", path, "reader", ""); got.Code != 404 {
		t.Fatal("disabled alert read route should be absent")
	}
	cfg.alertReadToken = "reader"
	handler := api(cfg, store)
	for _, tc := range []struct {
		url, token string
		code       int
	}{
		{path, cfg.readToken, 401},
		{path, cfg.alertToken, 401},
		{strings.Replace(path, "tokyo-test", "other", 1), "reader", 403},
		{path + "&service=other", "reader", 422},
		{path + "&status=open", "reader", 422},
		{path + "&dispatch=wrong", "reader", 422},
		{path + "&after=invalid", "reader", 422},
		{path + "&limit=5000", "reader", 422},
		{path + "&status=resolved&dispatch=none", "reader", 200},
	} {
		got := perform(handler, "GET", tc.url, tc.token, "")
		if got.Code != tc.code {
			t.Fatalf("GET %s: %d, want %d", tc.url, got.Code, tc.code)
		}
	}
	if store.listedScope != cfg.scope || store.alertFilter.Status != "resolved" || store.alertFilter.Dispatch != "none" {
		t.Fatal("scope or filters not forwarded")
	}
	store.err = errors.New("offline")
	if got := perform(handler, "GET", path, "reader", ""); got.Code != 503 {
		t.Fatal("must not mask a failed database read as an empty page")
	}
}

func TestDeploymentEndpointsIsolateReadAndWrite(t *testing.T) {
	cfg := testConfig()
	store := &intakeStub{}
	handler := api(cfg, store)
	const ingest = "/api/v1/webhooks/deployments"
	const read = "/internal/v1/deployments?service=sopilot-tokyo&environment=production&start=2026-12-11T01:00:00Z&end=2026-12-11T02:00:00Z"
	body := `{"deployment_id":"deploy.001","service":"sopilot-tokyo","environment":"production","version":"v2","occurred_at":"2026-12-11T01:10:00Z","url":"https://ci.example.invalid/deploys/1"}`
	for _, tc := range []struct {
		token, body string
		code        int
	}{
		{cfg.readToken, body, http.StatusUnauthorized},
		{cfg.deployToken, strings.Replace(body, "production", "staging", 1), http.StatusForbidden},
		{cfg.deployToken, strings.Replace(body, "deploys/1", "deploys/1?token=invalid", 1), http.StatusUnprocessableEntity},
		{cfg.deployToken, body, http.StatusAccepted},
	} {
		if got := perform(handler, "POST", ingest, tc.token, tc.body); got.Code != tc.code {
			t.Fatalf("status %d, want %d: %s", got.Code, tc.code, got.Body.String())
		}
	}
	if store.deployment.ID != "deploy.001" || store.deployment.Version != "v2" {
		t.Fatalf("unexpected deployment: %+v", store.deployment)
	}
	if got := perform(handler, "GET", read, cfg.deployToken, ""); got.Code != http.StatusUnauthorized {
		t.Fatalf("write token could query: %d", got.Code)
	}
	got := perform(handler, "GET", read, cfg.readToken, "")
	if got.Code != http.StatusOK || store.listedScope.Service != cfg.scope.Service ||
		store.end.Sub(store.start) != time.Hour || strings.TrimSpace(got.Body.String()) != `{"items":[]}` {
		t.Fatalf("unexpected query result: %d %s", got.Code, got.Body.String())
	}
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestBridgeRetryKeepsIdentityAndRequiresMatchingReceipt(t *testing.T) {
	cfg := testConfig()
	bridge := newBridgeClient(cfg)
	job := Job{ID: "5afe5c70-8052-44b2-aa89-5dd0b4913be0", Scope: cfg.scope, Alert: Alert{
		Name: cfg.alertName, Fingerprint: "abcdef", StartsAt: time.Date(2026, 12, 11, 1, 0, 0, 0, time.UTC),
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
		if reason, permanent := bridge.deliver(context.Background(), job); reason != want || permanent {
			t.Fatalf("reason %q, permanent %t, want %q", reason, permanent, want)
		}
	}
	if payloads[0] != payloads[1] || payloads[1] != payloads[2] {
		t.Fatal("retry changed the Python request")
	}
	var body bridgeIncident
	if err := json.Unmarshal([]byte(payloads[0]), &body); err != nil || body.Service != cfg.scope.Service ||
		body.ServiceVersion != "v1" || body.Fingerprint != "abcdef" {
		t.Fatalf("unexpected Python request: %v %+v", err, body)
	}
}

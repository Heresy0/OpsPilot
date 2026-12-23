package httpapi

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"testing"
	"time"

	"opspilot/control/internal/hotspot"
	"opspilot/control/internal/intake"
	"opspilot/control/internal/routing"
	"opspilot/control/internal/testkit"
)

type intakeStub struct {
	Store
	alerts      []intake.Alert
	scope       routing.Scope
	deployment  intake.Deployment
	listedScope routing.Scope
	alertFilter intake.Filter
	start, end  time.Time
	err         error
}

func (s *intakeStub) Ready(context.Context) error { return s.err }
func (s *intakeStub) ListAlerts(_ context.Context, scope routing.Scope, filter intake.Filter) (intake.Page, error) {
	s.listedScope, s.alertFilter = scope, filter
	return intake.Page{Items: []intake.Record{}}, s.err
}
func (s *intakeStub) SaveAlerts(_ context.Context, scope routing.Scope, alerts []intake.Alert) error {
	s.scope, s.alerts = scope, alerts
	return s.err
}
func (s *intakeStub) PutDeployment(_ context.Context, _ string, deployment intake.Deployment) error {
	s.deployment = deployment
	return s.err
}
func (s *intakeStub) ListDeployments(_ context.Context, source, service, env string, start, end time.Time) ([]intake.Deployment, error) {
	s.listedScope = routing.Scope{Source: source, Service: service, Environment: env}
	s.start, s.end = start, end
	return nil, s.err
}

func TestAlertIntakeChecksLabelsAndCommitsBeforeAck(t *testing.T) {
	cfg := testkit.Route()
	store := &intakeStub{}
	handler := New([]routing.Route{cfg}, store, nil)
	const path = "/api/v1/webhooks/alertmanager"
	body := `{"groupKey":"example","truncatedAlerts":0,"alerts":[
		{"status":"firing","labels":{"service":"someone-else","environment":"tokyo","alertname":"IndexingWorkerUnavailable"}},
		{"status":"firing","labels":{"service":"routed-index-worker","environment":"tokyo","alertname":"IndexingWorkerUnavailable","severity":"warning"},"fingerprint":"abcdef","startsAt":"2026-12-11T09:00:00+08:00","endsAt":"2026-12-11T10:00:00+08:00"},
		{"status":"resolved","labels":{"service":"routed-index-worker","environment":"tokyo","alertname":"IndexingWorkerUnavailable"},"fingerprint":"abc123","startsAt":"2026-12-11T09:00:00+08:00","endsAt":"2026-12-11T09:05:00+08:00"}]}`
	if got := testkit.Perform(handler, "POST", path, cfg.DeployToken, body); got.Code != http.StatusUnauthorized || store.alerts != nil {
		t.Fatalf("wrong token result: %d", got.Code)
	}
	got := testkit.Perform(handler, "POST", path, cfg.AlertToken, body)
	if got.Code != http.StatusAccepted || len(store.alerts) != 2 || store.scope != cfg.Scope ||
		store.alerts[0].Severity != "medium" || store.alerts[0].StartsAt.Hour() != 1 ||
		store.alerts[0].EndsAt != nil || store.alerts[1].EndsAt == nil {
		t.Fatalf("unexpected normalization (%d): %+v", got.Code, store.alerts)
	}
	store.err = errors.New("database unavailable")
	if got := testkit.Perform(handler, "POST", path, cfg.AlertToken, body); got.Code != http.StatusServiceUnavailable {
		t.Fatalf("failed commit got %d", got.Code)
	}
}

func TestSharedWebhookSeparatesServicesWithSameRule(t *testing.T) {
	routes := make([]routing.Route, 0, 2)
	for _, name := range []string{"orders", "payments"} {
		routes = append(routes, routing.Route{
			Scope:        routing.Scope{Service: name, Environment: "staging", Source: name + "-lab", Version: "v1"},
			LabelEnv:     "staging",
			AlertName:    "ApiDown",
			LabelService: name,
			AlertToken:   name + "-write",
		})
	}
	store := &intakeStub{}
	handler := New(routes, store, nil)
	const path = "/api/v1/webhooks/alertmanager"
	const body = `{"alerts":[
		{"status":"firing","labels":{"service":"orders","environment":"staging","alertname":"ApiDown"},"fingerprint":"aaa","startsAt":"2026-12-11T09:00:00Z"},
		{"status":"firing","labels":{"service":"payments","environment":"staging","alertname":"ApiDown"},"fingerprint":"bbb","startsAt":"2026-12-11T09:00:00Z"}]}`
	for i, route := range routes {
		got := testkit.Perform(handler, "POST", path, route.AlertToken, body)
		if got.Code != http.StatusAccepted || store.scope != route.Scope || len(store.alerts) != 1 ||
			store.alerts[0].Fingerprint != []string{"aaa", "bbb"}[i] {
			t.Fatalf("unexpected routing for %s: %d", route.Scope.Service, got.Code)
		}
	}
	if got := testkit.Perform(handler, "POST", path, "unknown", body); got.Code != http.StatusUnauthorized {
		t.Fatalf("unknown source returned %d", got.Code)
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
			cfg := testkit.Route()
			if !tc.disableFallback {
				cfg.LabelJobs = map[string]struct{}{"tokyo-api": {}, "tokyo-index-worker": {}}
			}
			store := &intakeStub{}
			body := `{"alerts":[{"status":"firing","labels":{"environment":"tokyo","alertname":"IndexingWorkerUnavailable",` +
				tc.labels + `},"fingerprint":"abcdef","startsAt":"2026-12-11T01:00:00Z"}]}`
			got := testkit.Perform(New([]routing.Route{cfg}, store, nil), "POST", path, cfg.AlertToken, body)
			var counts map[string]int
			if err := json.Unmarshal(got.Body.Bytes(), &counts); err != nil || got.Code != http.StatusAccepted ||
				counts["accepted"] != tc.accepted || counts["ignored"] != 1-tc.accepted ||
				store.scope != cfg.Scope || len(store.alerts) != tc.accepted {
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
	if _, err := routing.LoadSingle(); err == nil {
		t.Fatal("the alert reader cannot reuse a deployment token")
	}
	t.Setenv("OPSPILOT_ALERT_READ_TOKEN", strings.Repeat("v", 32))
	t.Setenv("OPSPILOT_ADDITIONAL_ALERT_NAMES", "QueueHigh,")
	if _, err := routing.LoadSingle(); err == nil {
		t.Fatal("expected invalid empty rule name")
	}
	t.Setenv("OPSPILOT_ADDITIONAL_ALERT_NAMES", "QueueHigh, WorkerSlow")
	multi, err := routing.LoadSingle()
	if err != nil || len(multi.AdditionalAlertNames) != 2 {
		t.Fatalf("additional names: %v", err)
	}
	store := &intakeStub{}
	batch := `{"alerts":[
		{"status":"firing","labels":{"alertname":"QueueHigh","service":"routed-index-worker","environment":"tokyo"},"fingerprint":"queue","startsAt":"2026-12-12T00:00:00Z"},
		{"status":"firing","labels":{"alertname":"QueueHighOther","service":"routed-index-worker","environment":"tokyo"}},
		{"status":"firing","labels":{"alertname":"WorkerSlow","service":"other","environment":"tokyo"}}
	]}`
	response := testkit.Perform(New([]routing.Route{multi}, store, nil), "POST", "/api/v1/webhooks/alertmanager", multi.AlertToken, batch)
	if response.Code != 202 || len(store.alerts) != 1 || store.alerts[0].Name != "QueueHigh" {
		t.Fatalf("expected exact match with original name: %s %+v", response.Body, store.alerts)
	}
	const key = "OPSPILOT_ALERT_LABEL_JOBS"
	t.Setenv(key, "tokyo-api, tokyo-index-worker")
	cfg, err := routing.LoadSingle()
	if err != nil || len(cfg.LabelJobs) != 2 {
		t.Fatalf("expected two allowed jobs, got %d (%v)", len(cfg.LabelJobs), err)
	}
	for _, job := range []string{"tokyo-api", "tokyo-index-worker"} {
		if _, ok := cfg.LabelJobs[job]; !ok {
			t.Fatalf("missing configured job %q", job)
		}
	}
	t.Setenv(key, "")
	if cfg, err := routing.LoadSingle(); err != nil || len(cfg.LabelJobs) != 0 {
		t.Fatalf("expected fallback disabled, got %d jobs (%v)", len(cfg.LabelJobs), err)
	}
	for _, value := range []string{"tokyo-api,", "tokyo-api,\ntokyo-index-worker", strings.Repeat("x", 81)} {
		t.Setenv(key, value)
		if _, err := routing.LoadSingle(); err == nil || !strings.Contains(err.Error(), key) {
			t.Fatal("expected invalid alert job configuration")
		}
	}
}

func TestAlertListAuthorizationAndFilters(t *testing.T) {
	const path = "/internal/v1/alerts?source=tokyo-test&service=sopilot-tokyo&environment=production"
	cfg, store := testkit.Route(), &intakeStub{}
	if got := testkit.Perform(New([]routing.Route{cfg}, store, nil), "GET", path, "reader", ""); got.Code != 404 {
		t.Fatal("disabled alert read route should be absent")
	}
	cfg.AlertReadToken = "reader"
	handler := New([]routing.Route{cfg}, store, nil)
	for _, tc := range []struct {
		url, token string
		code       int
	}{
		{path, cfg.ReadToken, 401},
		{path, cfg.AlertToken, 401},
		{strings.Replace(path, "tokyo-test", "other", 1), "reader", 403},
		{path + "&service=other", "reader", 422},
		{path + "&status=open", "reader", 422},
		{path + "&dispatch=wrong", "reader", 422},
		{path + "&after=invalid", "reader", 422},
		{path + "&limit=5000", "reader", 422},
		{path + "&status=resolved&dispatch=none", "reader", 200},
	} {
		got := testkit.Perform(handler, "GET", tc.url, tc.token, "")
		if got.Code != tc.code {
			t.Fatalf("GET %s: %d, want %d", tc.url, got.Code, tc.code)
		}
	}
	if store.listedScope != cfg.Scope || store.alertFilter.Status != "resolved" || store.alertFilter.Dispatch != "none" {
		t.Fatal("scope or filters not forwarded")
	}
	store.err = errors.New("offline")
	if got := testkit.Perform(handler, "GET", path, "reader", ""); got.Code != 503 {
		t.Fatal("must not mask a failed database read as an empty page")
	}
}

func TestDeploymentEndpointsIsolateReadAndWrite(t *testing.T) {
	cfg := testkit.Route()
	store := &intakeStub{}
	handler := New([]routing.Route{cfg}, store, nil)
	const ingest = "/api/v1/webhooks/deployments"
	const read = "/internal/v1/deployments?service=sopilot-tokyo&environment=production&start=2026-12-11T01:00:00Z&end=2026-12-11T02:00:00Z"
	body := `{"deployment_id":"deploy.001","service":"sopilot-tokyo","environment":"production","version":"v2","occurred_at":"2026-12-11T01:10:00Z","url":"https://ci.example.invalid/deploys/1"}`
	for _, tc := range []struct {
		token, body string
		code        int
	}{
		{cfg.ReadToken, body, http.StatusUnauthorized},
		{cfg.DeployToken, strings.Replace(body, "production", "staging", 1), http.StatusForbidden},
		{cfg.DeployToken, strings.Replace(body, "deploys/1", "deploys/1?token=invalid", 1), http.StatusUnprocessableEntity},
		{cfg.DeployToken, body, http.StatusAccepted},
	} {
		if got := testkit.Perform(handler, "POST", ingest, tc.token, tc.body); got.Code != tc.code {
			t.Fatalf("status %d, want %d: %s", got.Code, tc.code, got.Body.String())
		}
	}
	if store.deployment.ID != "deploy.001" || store.deployment.Version != "v2" {
		t.Fatalf("unexpected deployment: %+v", store.deployment)
	}
	if got := testkit.Perform(handler, "GET", read, cfg.DeployToken, ""); got.Code != http.StatusUnauthorized {
		t.Fatalf("write token could query: %d", got.Code)
	}
	got := testkit.Perform(handler, "GET", read, cfg.ReadToken, "")
	if got.Code != http.StatusOK || store.listedScope.Service != cfg.Scope.Service ||
		store.end.Sub(store.start) != time.Hour || strings.TrimSpace(got.Body.String()) != `{"items":[]}` {
		t.Fatalf("unexpected query result: %d %s", got.Code, got.Body.String())
	}
}

func TestHotspotAndRuleAuthorization(t *testing.T) {
	f := &heatStub{}
	c := testkit.Route()
	c.Tenant, c.Owner, c.AlertReadToken = "test-tenant", "alice", "read-alerts"
	path := "/internal/v1/alert-hotspots?source=tokyo-test&service=sopilot-tokyo&environment=production"
	handler := New([]routing.Route{c}, &intakeStub{}, f)
	for _, tc := range []struct {
		token, path string
		status      int
	}{
		{c.AlertToken, path, 401}, {c.AlertReadToken, path + "&owner=other", 422},
		{c.AlertReadToken, path + "&source=foo", 422},
		{c.AlertReadToken, "/internal/v1/alert-hotspots?source=other&service=sopilot-tokyo&environment=production", 403},
	} {
		if got := testkit.Perform(handler, http.MethodGet, tc.path, tc.token, ""); got.Code != tc.status {
			t.Errorf("status = %d", got.Code)
		}
	}
	if f.reads != 0 {
		t.Fatal("unauthorized read reached cache")
	}
	if got := testkit.Perform(handler, http.MethodGet, path, c.AlertReadToken, ""); f.reads != 1 || got.Code != 200 || got.Header().Get("Cache-Control") != "no-store" {
		t.Fatal("missing private result")
	}
	stub := &intakeStub{}
	c.AdditionalAlertNames = map[string]struct{}{"Backup": {}}
	handler = New([]routing.Route{c}, stub, nil)
	filter := "/internal/v1/alerts?source=tokyo-test&service=sopilot-tokyo&environment=production&rule="
	if got := testkit.Perform(handler, "GET", filter+"Other", c.AlertReadToken, ""); got.Code != 403 {
		t.Fatal("unknown rule")
	}
	if got := testkit.Perform(handler, "GET", filter+"Backup", c.AlertReadToken, ""); got.Code != 200 || stub.alertFilter.Rule != "Backup" {
		t.Fatal("lost filter")
	}
}

type heatStub struct{ reads int }

func (f *heatStub) Health() string { return "ready" }
func (f *heatStub) Describe(context.Context, routing.Scope) hotspot.Summary {
	f.reads++
	return hotspot.Summary{}
}

package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestRejectAmbiguousRoutes(t *testing.T) {
	file := filepath.Join(t.TempDir(), "routes.json")
	t.Setenv("OPSPILOT_ROUTES_FILE", file)
	t.Setenv("OPSPILOT_CONTROL_DSN", "test")
	t.Setenv("OPSPILOT_BRIDGE_URL", "http://127.0.0.1:8888")
	for _, prefix := range []string{"A_", "B_"} {
		for _, suffix := range []string{"ALERT", "ALERT_READ", "BRIDGE", "DEPLOYMENT", "DEPLOYMENT_READ", "RETRY"} {
			t.Setenv(prefix+suffix+"_TOKEN", strings.Repeat(prefix+suffix, 12))
		}
	}
	a := `{"tenant_id":"tenant","owner":"alice","source":"test","service":"worker","environment":"staging","label_service":"worker","label_environment":"test","rules":["Down"],"version":"1","prefix":"A_"}`
	b := strings.ReplaceAll(strings.ReplaceAll(a, "A_", "B_"), "worker", "api")
	write := func(other string) {
		if err := os.WriteFile(file, []byte(`{"routes":[`+a+","+other+"]}"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	write(a)
	if _, err := loadRoutes(); err == nil {
		t.Fatal("accepted duplicate scope")
	}
	write(b)
	if _, err := loadRoutes(); err != nil {
		t.Fatal(err)
	}
	t.Setenv("B_ALERT_TOKEN", os.Getenv("A_ALERT_TOKEN"))
	if _, err := loadRoutes(); err == nil {
		t.Fatal("accepted ambiguous credentials")
	}
}

func TestPostgresRouteOwnerAndAuditedRetry(t *testing.T) {
	ctx, s, source := testPostgresStore(t)
	cfg := testConfig()
	cfg.scope.Source = source
	cfg.owner = "alice"
	cfg.tenant = "test"
	cfg.retryToken = "retry"
	if err := s.bindRoutes(ctx, []config{cfg}); err != nil {
		t.Fatal(err)
	}
	defer s.pool.Exec(ctx, "DELETE FROM opspilot_control.route_owners WHERE source=$1", source)
	other := cfg
	other.owner = "bob"
	if err := s.bindRoutes(ctx, []config{other}); err == nil {
		t.Fatal("owner mutation was allowed")
	}
	if err := s.SaveAlerts(ctx, cfg.scope, []Alert{{Fingerprint: "abc", Name: "Down", Status: "firing", Severity: "high", StartsAt: time.Now()}}); err != nil {
		t.Fatal(err)
	}
	job, err := s.Claim(ctx, cfg.scope, time.Minute)
	if err != nil || job == nil {
		t.Fatal(err)
	}
	if err = s.Fail(ctx, job.ID, job.LeaseToken, "BRIDGE_ID_CONFLICT", nil); err != nil {
		t.Fatal(err)
	}
	page, err := s.ListAlerts(ctx, cfg.scope, AlertFilter{Dispatch: "failed"})
	if err != nil || len(page.Items) != 1 {
		t.Fatal(err)
	}
	path := "/internal/v1/alerts/" + page.Items[0].ID + "/retry"
	h := api(cfg, s)
	body := `{"actor":"alice","reason":"scope checked"}`
	if r := perform(h, "POST", path, cfg.alertToken, body); r.Code != 401 {
		t.Fatal(r.Code)
	}
	for _, expected := range []int{202, 409} {
		if r := perform(h, "POST", path, cfg.retryToken, body); r.Code != expected {
			t.Fatalf("got %d want %d", r.Code, expected)
		}
	}
	retry, err := s.Claim(ctx, cfg.scope, time.Minute)
	if err != nil || retry == nil || retry.ID != job.ID {
		t.Fatal("retry did not reuse incident ID")
	}
	tag, err := s.pool.Exec(ctx, "DELETE FROM opspilot_control.retry_audit WHERE job_id=$1::text::uuid AND actor='alice' AND reason='scope checked'", job.ID)
	if err != nil || tag.RowsAffected() != 1 {
		t.Fatal("missing or duplicated audit")
	}
}

package postgres

import (
	"strings"
	"testing"
	"time"

	"opspilot/control/internal/hotspot"
	"opspilot/control/internal/httpapi"
	"opspilot/control/internal/intake"
	"opspilot/control/internal/routing"
	"opspilot/control/internal/testkit"
)

func TestPostgresMetricsWithoutRedis(t *testing.T) {
	_, store, source := testPostgresStore(t)
	cfg := testkit.Route()
	cfg.Scope.Source = source
	cfg.AlertReadToken = "metrics-reader"
	routes := []routing.Route{cfg}
	heat := hotspot.Open(hotspot.Config{}, routes, store)
	if heat != nil {
		t.Fatal("disabled mode created a Redis tracker")
	}
	handler := httpapi.New(routes, store, heat)
	if r := testkit.Perform(handler, "GET", "/metrics", cfg.AlertToken, ""); r.Code != 401 {
		t.Fatalf("write token has metrics access: %d", r.Code)
	}
	r := testkit.Perform(handler, "GET", "/metrics", cfg.AlertReadToken, "")
	if r.Code != 200 {
		t.Fatalf("metrics unavailable: %d", r.Code)
	}
	for _, metric := range []string{"opspilot_dispatch_depth ", "opspilot_db_busy_connections ", "opspilot_hotspot_degraded 0\n"} {
		if !strings.Contains(r.Body.String(), metric) {
			t.Errorf("missing metric %q", metric)
		}
	}
	r = testkit.Perform(handler, "GET", "/readyz", "", "")
	if r.Code != 200 || !strings.Contains(r.Body.String(), `"hotspots":"disabled"`) {
		t.Fatalf("unexpected readiness: %d %s", r.Code, r.Body.String())
	}
}

func TestPostgresRouteOwnerAndAuditedRetry(t *testing.T) {
	ctx, s, source := testPostgresStore(t)
	cfg := testkit.Route()
	cfg.Scope.Source = source
	cfg.Owner = "alice"
	cfg.Tenant = "test"
	cfg.RetryToken = "retry"
	if err := s.BindRoutes(ctx, []routing.Route{cfg}); err != nil {
		t.Fatal(err)
	}
	defer s.pool.Exec(ctx, "DELETE FROM opspilot_control.route_owners WHERE source=$1", source)
	other := cfg
	other.Owner = "bob"
	if err := s.BindRoutes(ctx, []routing.Route{other}); err == nil {
		t.Fatal("owner mutation was allowed")
	}
	if err := s.SaveAlerts(ctx, cfg.Scope, []intake.Alert{{Fingerprint: "abc", Name: "Down", Status: "firing", Severity: "high", StartsAt: time.Now()}}); err != nil {
		t.Fatal(err)
	}
	job, err := s.Claim(ctx, cfg.Scope, time.Minute)
	if err != nil || job == nil {
		t.Fatal(err)
	}
	if err = s.Fail(ctx, job.ID, job.LeaseToken, "BRIDGE_ID_CONFLICT", nil); err != nil {
		t.Fatal(err)
	}
	page, err := s.ListAlerts(ctx, cfg.Scope, intake.Filter{Dispatch: "failed"})
	if err != nil || len(page.Items) != 1 {
		t.Fatal(err)
	}
	path := "/internal/v1/alerts/" + page.Items[0].ID + "/retry"
	h := httpapi.New([]routing.Route{cfg}, s, nil)
	body := `{"actor":"alice","reason":"scope checked"}`
	if r := testkit.Perform(h, "POST", path, cfg.AlertToken, body); r.Code != 401 {
		t.Fatal(r.Code)
	}
	for _, expected := range []int{202, 409} {
		if r := testkit.Perform(h, "POST", path, cfg.RetryToken, body); r.Code != expected {
			t.Fatalf("got %d want %d", r.Code, expected)
		}
	}
	retry, err := s.Claim(ctx, cfg.Scope, time.Minute)
	if err != nil || retry == nil || retry.ID != job.ID {
		t.Fatal("retry did not reuse incident ID")
	}
	tag, err := s.pool.Exec(ctx, "DELETE FROM opspilot_control.retry_audit WHERE job_id=$1::text::uuid AND actor='alice' AND reason='scope checked'", job.ID)
	if err != nil || tag.RowsAffected() != 1 {
		t.Fatal("missing or duplicated audit")
	}
}

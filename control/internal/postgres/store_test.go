package postgres

import (
	"context"
	"errors"
	"fmt"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"opspilot/control/internal/dispatch"
	"opspilot/control/internal/intake"
	"opspilot/control/internal/routing"
)

func testPostgresStore(t *testing.T) (context.Context, *Store, string) {
	t.Helper()
	dsn := os.Getenv("OPSPILOT_CONTROL_TEST_DSN")
	if dsn == "" {
		t.Skip("set OPSPILOT_CONTROL_TEST_DSN to an isolated PostgreSQL test database")
	}
	config, err := pgxpool.ParseConfig(dsn)
	if err != nil || !strings.HasSuffix(config.ConnConfig.Database, "_test") {
		t.Fatal("OPSPILOT_CONTROL_TEST_DSN must name a database ending in _test")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	t.Cleanup(cancel)
	store, err := Open(ctx, dsn)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(store.Close)
	if err := store.Ready(ctx); err != nil {
		t.Fatal(err)
	}
	var source string
	if err := store.pool.QueryRow(ctx, "SELECT 'test-' || gen_random_uuid()::text").Scan(&source); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		cleanupCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		for _, query := range []string{
			"DELETE FROM opspilot_control.alerts WHERE source = $1",
			"DELETE FROM opspilot_control.deployments WHERE source = $1",
		} {
			if _, err := store.pool.Exec(cleanupCtx, query, source); err != nil {
				t.Errorf("clean up test source: %v", err)
			}
		}
	})
	return ctx, store, source
}

func TestDispatchMetricsAndBacklogs(t *testing.T) {
	ctx, store, source := testPostgresStore(t)
	scope := routing.Scope{Source: source, Service: "worker", Environment: "staging", Version: "v1"}
	before, err := store.Metrics(ctx)
	if err != nil {
		t.Fatal(err)
	}
	alert := intake.Alert{Fingerprint: "worker", Name: "WorkerDown", Status: "firing", Severity: "high", StartsAt: time.Now().UTC()}
	if err := store.SaveAlerts(ctx, scope, []intake.Alert{alert}); err != nil {
		t.Fatal(err)
	}
	check := func(depth, failed int64) {
		t.Helper()
		stats, err := store.Metrics(ctx)
		if err != nil || stats.Depth != before.Depth+depth || stats.Failed != before.Failed+failed {
			t.Fatalf("dispatch metrics: before=%+v after=%+v err=%v", before, stats, err)
		}
		backlogs, err := store.Backlogs(ctx)
		if err != nil || backlogs[[3]string{source, scope.Service, scope.Environment}] != depth {
			t.Fatalf("route backlogs: %v, %v", backlogs, err)
		}
	}
	check(1, 0)
	job, err := store.Claim(ctx, scope, time.Minute)
	if err != nil || job == nil {
		t.Fatal(job, err)
	}
	check(1, 0)
	if err := store.Fail(ctx, job.ID, job.LeaseToken, "permanent", nil); err != nil {
		t.Fatal(err)
	}
	check(0, 1)
}

func TestPostgresAlertJobs(t *testing.T) {
	ctx, store, source := testPostgresStore(t)
	scope := routing.Scope{Source: source, Service: "index-worker", Environment: "staging", Version: "v1"}
	rotatedScope := scope
	rotatedScope.Version = "v2"
	start := time.Date(2026, 12, 10, 12, 0, 0, 123456789, time.UTC)
	end := start.Add(time.Hour)
	firing := intake.Alert{Fingerprint: "same", Name: "WorkerUnavailable", Status: "firing", Severity: "critical", StartsAt: start, EndsAt: &end}
	resolvedFirst := firing
	resolvedFirst.Status = "resolved"
	if err := store.SaveAlerts(ctx, scope, []intake.Alert{resolvedFirst}); err != nil {
		t.Fatal(err)
	}
	if err := store.SaveAlerts(ctx, rotatedScope, []intake.Alert{firing}); err != nil {
		t.Fatal(err)
	}
	requireNoPostgresJob(t, ctx, store, scope)
	page, err := store.ListAlerts(ctx, scope, intake.Filter{Status: "resolved", Dispatch: "none"})
	if err != nil || len(page.Items) != 1 || page.Items[0].IncidentID != nil ||
		page.Items[0].EndsAt == nil || !page.Items[0].EndsAt.Equal(end) {
		t.Fatalf("resolution without a dispatch: %+v, %v", page, err)
	}
	if item := page.Items[0]; item.EventID != nil || item.TicketMode != nil || item.ActiveCount != nil || item.Minimum != nil {
		t.Fatalf("unexpected event fields on standalone alert: %+v", item)
	}

	// The same fingerprint can fire again. Differences below PostgreSQL's
	// native timestamp resolution still denote distinct occurrences.
	firing.StartsAt = start.Add(time.Nanosecond)
	senders := 4
	var sendersDone sync.WaitGroup
	errorsBySender := make(chan error, senders)
	for range senders {
		sendersDone.Go(func() { errorsBySender <- store.SaveAlerts(ctx, scope, []intake.Alert{firing}) })
	}
	sendersDone.Wait()
	close(errorsBySender)
	for err := range errorsBySender {
		if err != nil {
			t.Fatal(err)
		}
	}
	resolved := firing
	resolved.Status = "resolved"
	resolved.Severity = "warning"
	recoveredAt := start.Add(time.Minute)
	resolved.EndsAt = &recoveredAt
	if err := store.SaveAlerts(ctx, rotatedScope, []intake.Alert{resolved, firing}); err != nil {
		t.Fatal(err)
	}
	var occurrences, resolvedOnOriginalVersion int
	if err := store.pool.QueryRow(ctx, `
		SELECT count(*), count(*) FILTER (WHERE status = 'resolved' AND version = $4)
		FROM opspilot_control.alerts
		WHERE source = $1 AND fingerprint = $2 AND starts_at_ns = $3
	`, source, firing.Fingerprint, firing.StartsAt.Nanosecond()%1000, scope.Version).
		Scan(&occurrences, &resolvedOnOriginalVersion); err != nil || occurrences != 1 || resolvedOnOriginalVersion != 1 {
		t.Fatalf("version rotation must resolve the original occurrence: rows=%d original=%d err=%v",
			occurrences, resolvedOnOriginalVersion, err)
	}

	// Reopening the connection must not drop accepted alerts or their work.
	worker, err := Open(ctx, os.Getenv("OPSPILOT_CONTROL_TEST_DSN"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(worker.Close)
	requireDispatchable(t, ctx, worker, rotatedScope, true)
	job, err := worker.Claim(ctx, rotatedScope, time.Minute)
	if err != nil || job == nil {
		t.Fatalf("claim initial job: %v, %v", job, err)
	}
	if job.Attempt != 1 || job.Scope != scope || job.Alert.Status != "firing" ||
		job.Alert.Severity != firing.Severity || !job.Alert.StartsAt.Equal(firing.StartsAt) ||
		job.Alert.EndsAt == nil || !job.Alert.EndsAt.Equal(end) {
		t.Fatalf("dispatch should use the original firing payload: %+v", job)
	}
	page, err = store.ListAlerts(ctx, scope, intake.Filter{Dispatch: "running"})
	if err != nil || len(page.Items) != 1 || page.Items[0].Attempts != 1 ||
		page.Items[0].IncidentID != nil || page.Items[0].Status != "resolved" {
		t.Fatalf("an unconfirmed dispatch must not link a ticket: %+v, %v", page, err)
	}
	requireNoPostgresJob(t, ctx, store, scope)

	if _, err := store.pool.Exec(ctx, `
		UPDATE opspilot_control.incident_jobs SET lease_expires_at = clock_timestamp() - interval '1 second'
		WHERE id = $1::text::uuid
	`, job.ID); err != nil {
		t.Fatal(err)
	}
	requireDispatchable(t, ctx, worker, rotatedScope, true)
	reclaimed, err := worker.Claim(ctx, rotatedScope, time.Minute)
	if err != nil || reclaimed == nil || reclaimed.ID != job.ID || reclaimed.Attempt != 2 || reclaimed.LeaseToken == job.LeaseToken {
		t.Fatalf("expired lease must issue another token for the same job: %v, %v", reclaimed, err)
	}
	if err := store.Complete(ctx, job.ID, job.LeaseToken); !errors.Is(err, dispatch.ErrLeaseLost) {
		t.Fatalf("stale completion: got %v, want ErrLeaseLost", err)
	}
	if err := store.Fail(ctx, job.ID, job.LeaseToken, "obsolete_worker", nil); !errors.Is(err, dispatch.ErrLeaseLost) {
		t.Fatalf("stale failure: got %v, want ErrLeaseLost", err)
	}

	retryAt := time.Now().Add(time.Hour)
	if err := worker.Fail(ctx, reclaimed.ID, reclaimed.LeaseToken, "retryable", &retryAt); err != nil {
		t.Fatal(err)
	}
	requireNoPostgresJob(t, ctx, store, scope)
	if _, err := store.pool.Exec(ctx, `
		UPDATE opspilot_control.incident_jobs SET available_at = clock_timestamp() - interval '1 second'
		WHERE id = $1::text::uuid
	`, job.ID); err != nil {
		t.Fatal(err)
	}
	requireDispatchable(t, ctx, store, rotatedScope, true)
	retry, err := store.Claim(ctx, rotatedScope, time.Minute)
	if err != nil || retry == nil || retry.ID != job.ID || retry.Attempt != 3 {
		t.Fatalf("retry job: %v, %v", retry, err)
	}
	if err := store.Complete(ctx, retry.ID, retry.LeaseToken); err != nil {
		t.Fatal(err)
	}
	page, err = store.ListAlerts(ctx, rotatedScope, intake.Filter{Dispatch: "completed"})
	if err != nil || len(page.Items) != 1 || page.Items[0].IncidentID == nil ||
		*page.Items[0].IncidentID != retry.ID || !page.Items[0].StartsAt.Equal(firing.StartsAt) ||
		page.Items[0].Version != scope.Version || page.Items[0].LastError != nil {
		t.Fatalf("completed incident link: %+v, %v", page, err)
	}
	requireNoPostgresJob(t, ctx, worker, scope)

	invalid := firing
	invalid.Fingerprint = "z-invalid"
	invalid.Status = "invalid"
	firing.Fingerprint = "would-be-rolled-back"
	if err := store.SaveAlerts(ctx, scope, []intake.Alert{firing, invalid}); err == nil {
		t.Fatal("accepting an invalid status should fail the entire batch")
	}
	requireNoPostgresJob(t, ctx, worker, scope)
}

func TestPostgresAlertPagination(t *testing.T) {
	ctx, store, source := testPostgresStore(t)
	scope := routing.Scope{Source: source, Service: "index-worker", Environment: "staging", Version: "v1"}
	start := time.Now().UTC().Truncate(time.Second)
	var alerts []intake.Alert
	for i := 0; i <= alertPageSize; i++ {
		alerts = append(alerts, intake.Alert{Fingerprint: "same", Name: "QueueHigh", Severity: "high",
			Status: "firing", StartsAt: start.Add(time.Duration(i))})
	}
	if err := store.SaveAlerts(ctx, scope, alerts); err != nil {
		t.Fatal(err)
	}
	filter := intake.Filter{Status: "firing"}
	first, err := store.ListAlerts(ctx, scope, filter)
	if err != nil || len(first.Items) != alertPageSize || first.Next == nil ||
		!first.Items[0].StartsAt.Equal(alerts[alertPageSize].StartsAt) {
		t.Fatalf("unexpected first page: %+v, %v", first, err)
	}
	if err := filter.After.Scan(*first.Next); err != nil {
		t.Fatal(err)
	}
	resolved := alerts[1]
	resolved.Status = "resolved"
	end := start.Add(time.Hour)
	resolved.EndsAt = &end
	if err := store.SaveAlerts(ctx, scope, []intake.Alert{resolved}); err != nil {
		t.Fatal(err)
	}
	second, err := store.ListAlerts(ctx, scope, filter)
	if err != nil || len(second.Items) != 1 || second.Next != nil || !second.Items[0].StartsAt.Equal(start) {
		t.Fatalf("unexpected second page: %+v, %v", second, err)
	}
}

func TestPostgresClaimsStayInScope(t *testing.T) {
	ctx, store, source := testPostgresStore(t)
	_, _, otherSource := testPostgresStore(t)
	scope := routing.Scope{Source: source, Service: "index-worker", Environment: "staging", Version: "v1"}
	foreignSource := routing.Scope{Source: otherSource, Service: scope.Service, Environment: scope.Environment, Version: scope.Version}
	foreignService := routing.Scope{Source: source, Service: "api", Environment: scope.Environment, Version: scope.Version}
	foreignEnvironment := routing.Scope{Source: source, Service: scope.Service, Environment: "production", Version: scope.Version}
	foreignScopes := []routing.Scope{foreignSource, foreignService, foreignEnvironment}
	alert := intake.Alert{Fingerprint: "same", Name: "WorkerUnavailable", Status: "firing", Severity: "warning", StartsAt: time.Now()}
	for _, foreign := range foreignScopes {
		if err := store.SaveAlerts(ctx, foreign, []intake.Alert{alert}); err != nil {
			t.Fatal(err)
		}
	}
	page, err := store.ListAlerts(ctx, scope, intake.Filter{})
	if err != nil || len(page.Items) != 0 {
		t.Fatalf("foreign alerts leaked: %+v, %v", page, err)
	}
	requireNoPostgresJob(t, ctx, store, scope)
	if err := store.SaveAlerts(ctx, scope, []intake.Alert{alert}); err != nil {
		t.Fatal(err)
	}
	for _, wanted := range append([]routing.Scope{scope}, foreignScopes...) {
		requireDispatchable(t, ctx, store, wanted, true)
		job, err := store.Claim(ctx, wanted, time.Minute)
		if err != nil || job == nil || job.Scope != wanted {
			t.Fatalf("claim in scope %+v: %+v, %v", wanted, job, err)
		}
		if err := store.Complete(ctx, job.ID, job.LeaseToken); err != nil {
			t.Fatal(err)
		}
		requireDispatchable(t, ctx, store, wanted, false)
	}
}

func requireDispatchable(t *testing.T, ctx context.Context, store *Store, scope routing.Scope, want bool) {
	t.Helper()
	if ready, err := store.Dispatchable(ctx, scope); err != nil || ready != want {
		t.Fatalf("dispatchable %+v: got %t, %v, want %t", scope, ready, err, want)
	}
}

func requireNoPostgresJob(t *testing.T, ctx context.Context, store *Store, scope routing.Scope) {
	t.Helper()
	requireDispatchable(t, ctx, store, scope, false)
	job, err := store.Claim(ctx, scope, time.Minute)
	if err != nil || job != nil {
		t.Fatalf("expected no claimable job: %v, %v", job, err)
	}
}

func TestPostgresDeployments(t *testing.T) {
	ctx, store, source := testPostgresStore(t)
	start := time.Date(2026, 12, 10, 12, 0, 0, 123456789, time.UTC)
	base := intake.Deployment{ID: "rollout-00", Service: "index-worker", Environment: "staging", Version: "v1",
		URL: "https://deploy.example.test/run/0", OccurredAt: start}
	for i := range 12 {
		deployment := base
		deployment.ID = fmt.Sprintf("rollout-%02d", i)
		deployment.OccurredAt = start.Add(time.Duration(i))
		if err := store.PutDeployment(ctx, source, deployment); err != nil {
			t.Fatal(err)
		}
	}
	if err := store.PutDeployment(ctx, source, base); err != nil {
		t.Fatalf("exact replay: %v", err)
	}
	changed := base
	changed.OccurredAt = start.Add(time.Nanosecond)
	if err := store.PutDeployment(ctx, source, changed); !errors.Is(err, intake.ErrDeploymentConflict) {
		t.Fatalf("changed replay: got %v, want ErrDeploymentConflict", err)
	}
	changed.Environment = "production"
	if err := store.PutDeployment(ctx, source, changed); err != nil {
		t.Fatal(err)
	}
	end := start.Add(10 * time.Nanosecond)
	deployments, err := store.ListDeployments(ctx, source, base.Service, base.Environment, start, end)
	if err != nil {
		t.Fatal(err)
	}
	if len(deployments) != 10 || deployments[0].ID != "rollout-10" || !deployments[0].OccurredAt.Equal(end) ||
		deployments[9].ID != "rollout-01" {
		t.Fatalf("expected the latest ten deployments in scope and inclusive time bounds: %v", deployments)
	}
}

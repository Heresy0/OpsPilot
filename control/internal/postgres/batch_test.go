package postgres

import (
	"net/http"
	"sync"
	"testing"
	"time"

	"opspilot/control/internal/httpapi"
	"opspilot/control/internal/intake"
	"opspilot/control/internal/routing"
	"opspilot/control/internal/testkit"
)

func TestFullWritersNeverAcknowledge(t *testing.T) {
	cfg := testkit.Route()
	db := &Store{writers: make(chan struct{})}
	start := time.Now()
	got := testkit.Perform(httpapi.New([]routing.Route{cfg}, db, nil), "POST", "/api/v1/webhooks/alertmanager", cfg.AlertToken, `{"alerts":[]}`)
	if got.Code != http.StatusServiceUnavailable || time.Since(start) > 2*time.Second {
		t.Fatalf("no backpressure: %d", got.Code)
	}
}

func TestPostgresBatchCommitAndOverlap(t *testing.T) {
	ctx, store, source := testPostgresStore(t)
	store.BatchWrite = true
	scope := routing.Scope{Source: source, Service: "worker", Environment: "staging", Version: "v1"}
	start := time.Now().UTC()
	a := intake.Alert{Fingerprint: "a", Name: "Down", Status: "firing", Severity: "high", StartsAt: start}
	b := a
	b.Fingerprint = "b"
	ra, rb := a, b
	ra.Status, rb.Status = "resolved", "resolved"
	ra.EndsAt, rb.EndsAt = &start, &start
	var mu sync.Mutex
	var total intake.Counts
	store.AfterCommit = func(got routing.Scope, at time.Time, delta map[string]intake.Counts) {
		mu.Lock()
		defer mu.Unlock()
		if got != scope || at.IsZero() {
			t.Error("lost scope or time")
		}
		total = total.Plus(delta["Down"])
	}
	bad := a
	bad.Status = "invalid"
	bad.Fingerprint = "z"
	if err := store.SaveAlerts(ctx, scope, []intake.Alert{a, bad}); err == nil || total != (intake.Counts{}) {
		t.Fatal("counted uncommitted batch")
	}
	requireNoPostgresJob(t, ctx, store, scope)
	if err := store.SaveAlerts(ctx, scope, []intake.Alert{rb, a, b, ra}); err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	for n := range 8 {
		wg.Go(func() {
			items := []intake.Alert{a, b}
			if n%2 == 1 {
				items = []intake.Alert{b, a}
			}
			if err := store.SaveAlerts(ctx, scope, items); err != nil {
				t.Error(err)
			}
		})
	}
	wg.Wait()
	if total != (intake.Counts{Firing: 18, Resolved: 2, NewJobs: 1, NewInstances: 2}) {
		t.Fatalf("bad commit counts: %+v", total)
	}
	job, err := store.Claim(ctx, scope, time.Minute)
	if err != nil || job == nil || job.Alert.Fingerprint != "a" {
		t.Fatalf("same-batch order lost: %+v %v", job, err)
	}
	requireNoPostgresJob(t, ctx, store, scope)
}

func TestPostgresSingleStatementOnlyReportsCommittedRows(t *testing.T) {
	ctx, store, source := testPostgresStore(t)
	store.BatchWrite = true
	scope := routing.Scope{Source: source, Service: "worker", Environment: "staging", Version: "v1"}
	item := intake.Alert{Fingerprint: "one", Name: "Down", Status: "firing", Severity: "high", StartsAt: time.Now()}
	var changes []intake.Counts
	store.AfterCommit = func(_ routing.Scope, _ time.Time, delta map[string]intake.Counts) {
		page, err := store.ListAlerts(ctx, scope, intake.Filter{})
		if err != nil || len(page.Items) != 1 || page.Items[0].Dispatch != "pending" {
			t.Fatalf("uncommitted alert at notify: %v %v", page, err)
		}
		changes = append(changes, delta[item.Name])
	}
	bad := item
	bad.Status = "bad"
	if err := store.SaveAlerts(ctx, scope, []intake.Alert{bad}); err == nil || len(changes) > 0 {
		t.Fatal("published rejected single statement")
	}
	for range 2 {
		if err := store.SaveAlerts(ctx, scope, []intake.Alert{item}); err != nil {
			t.Fatal(err)
		}
	}
	if len(changes) != 2 || changes[0] != (intake.Counts{Firing: 1, NewJobs: 1, NewInstances: 1}) || changes[1] != (intake.Counts{Firing: 1}) {
		t.Fatalf("invalid single-statement counts: %v", changes)
	}
}

func TestIndependentBatchMatchesSerial(t *testing.T) {
	ctx, s, source := testPostgresStore(t)
	scope := routing.Scope{Source: source, Service: "worker", Environment: "staging", Version: "v2"}
	at := time.Date(2026, 12, 1, 15, 0, 0, 123456999, time.FixedZone("east", 8*3600))
	end := at.Add(999 * time.Nanosecond)
	for _, batch := range []bool{false, true} {
		s.BatchWrite = batch
		scope.Service = map[bool]string{false: "serial", true: "batched"}[batch]
		a := intake.Alert{Name: "Down", Fingerprint: "same", StartsAt: at, Status: "firing", Severity: "low", EndsAt: &end}
		b := a
		b.Name, b.Severity, b.StartsAt, b.EndsAt = "High", "critical", at.Add(time.Nanosecond), nil
		fresh := a
		fresh.Fingerprint = "distinct"
		var notices []uint64
		s.Wake = func(_ routing.Scope, n uint64) { notices = append(notices, n) }
		var deltas []map[string]intake.Counts
		s.AfterCommit = func(_ routing.Scope, _ time.Time, d map[string]intake.Counts) { deltas = append(deltas, d) }
		if err := s.SaveAlerts(ctx, scope, []intake.Alert{b, a, fresh}); err != nil {
			t.Fatal(err)
		}
		a.Name, a.Severity = "Changed", "medium"
		if err := s.SaveAlerts(ctx, scope, []intake.Alert{a, b, fresh}); err != nil {
			t.Fatal(err)
		}
		if len(notices) != 1 || notices[0] != 3 || len(deltas) != 2 ||
			deltas[0]["Down"] != (intake.Counts{Firing: 2, NewInstances: 2, NewJobs: 2}) ||
			deltas[0]["High"] != (intake.Counts{Firing: 1, NewInstances: 1, NewJobs: 1}) ||
			deltas[1]["Changed"] != (intake.Counts{Firing: 1}) {
			t.Fatal(notices, deltas)
		}
		dbAssert(t, s, `count(*)=3 AND count(*) FILTER(WHERE a.starts_at=$3 AND a.starts_at_ns=999
            AND j.trigger_name='Down' AND j.trigger_severity='low' AND j.trigger_ends_at=$4
            AND j.trigger_ends_at_ns=998)=2 AND count(*) FILTER(WHERE a.starts_at=$5 AND a.starts_at_ns=0
            AND j.trigger_name='High' AND j.trigger_severity='critical' AND j.trigger_ends_at IS NULL
            AND j.trigger_ends_at_ns IS NULL)=1 FROM opspilot_control.alerts a
            JOIN opspilot_control.incident_jobs j ON j.alert_id=a.id
            WHERE a.source=$1 AND a.service=$2`, source, scope.Service, at.Truncate(time.Microsecond),
			end.Truncate(time.Microsecond), b.StartsAt)
	}
}

package main

import (
	"context"
	"net/http"
	"sync"
	"testing"
	"time"
)

func TestTuningAndRoundRobin(t *testing.T) {
	for _, env := range []map[string]string{
		{"OPSPILOT_DISPATCH_WORKERS": "0"}, {"OPSPILOT_DISPATCH_WORKERS": "65"},
		{"OPSPILOT_DISPATCH_WORKERS": "2", "OPSPILOT_DISPATCH_PER_ROUTE": "3"},
		{"OPSPILOT_ALERT_BATCH_WRITE": "on?"}, {"OPSPILOT_DISPATCH_PER_ROUTE": "2"},
	} {
		if _, err := parseTuning(func(k string) string { return env[k] }); err == nil {
			t.Fatal("accepted invalid tuning")
		}
	}
	hot, cold := testConfig(), testConfig()
	cold.scope.Service = "cold"
	p := newPool([]config{hot, cold}, tuning{workers: 4}, nil, nil)
	now := time.Now()
	r, g, _ := p.take(now)
	if r.scope != hot.scope {
		t.Fatal("wrong first route")
	}
	other, gen, _ := p.take(now)
	if other.scope != cold.scope {
		t.Fatal("missed cold route")
	}
	p.release(other, gen, false, time.Second, nil)
	p.notify(cold.scope)
	for i := 0; i < 2; i++ {
		if got, _, _ := p.take(now); got != r {
			t.Fatal("limited route admitted early")
		}
	}
	if got, _, pause := p.take(now); got != nil || pause <= 0 {
		t.Fatal("overbooked a route")
	}
	p.release(r, g, true, 0, nil)
	if got, _, _ := p.take(now.Add(2 * time.Second)); got != other {
		t.Fatal("did not resume cold route")
	}
}

type denied struct{}

func (denied) permit(context.Context, Scope) (time.Duration, error) { return time.Second, nil }

func TestOnlyOnePermitProbePerRouteWhileDeliveriesOverlap(t *testing.T) {
	p := newPool([]config{testConfig()}, tuning{workers: 3}, nil, denied{})
	first, gen, _ := p.take(time.Now())
	if r, _, _ := p.take(time.Now()); first == nil || r != nil {
		t.Fatal("simultaneous probes could spend multiple tokens on one job")
	}
	p.claimed(first)
	second, gen2, _ := p.take(time.Now())
	if second == nil || second.busy != 2 {
		t.Fatal("delivery unnecessarily blocked another claim")
	}
	p.release(first, gen, true, 0, nil)
	if r, _, _ := p.take(time.Now()); r != nil {
		t.Fatal("an earlier delivery released the next probe")
	}
	p.release(second, gen2, false, time.Second, nil)
	if r, _, _ := p.take(time.Now().Add(2 * time.Second)); r == nil {
		t.Fatal("probe did not resume after denial")
	}
}

func TestDeniedNeverTakesLeaseAndFullWritersNeverAcknowledge(t *testing.T) {
	if job, delay, err := claimNext(t.Context(), nil, Scope{}, denied{}); job != nil || delay <= 0 || err != nil {
		t.Fatal("denied permit is not work or a dispatch failure")
	}
	cfg := testConfig()
	db := &PostgresStore{writers: make(chan struct{})}
	start := time.Now()
	got := perform(api(cfg, db), "POST", "/api/v1/webhooks/alertmanager", cfg.alertToken, `{"alerts":[]}`)
	if got.Code != http.StatusServiceUnavailable || time.Since(start) > 2*time.Second {
		t.Fatalf("no backpressure: %d", got.Code)
	}
}

func TestPostgresBatchCommitAndOverlap(t *testing.T) {
	ctx, store, source := testPostgresStore(t)
	store.batchWrite = true
	scope := Scope{Source: source, Service: "worker", Environment: "staging", Version: "v1"}
	start := time.Now().UTC()
	a := Alert{Fingerprint: "a", Name: "Down", Status: "firing", Severity: "high", StartsAt: start}
	b := a
	b.Fingerprint = "b"
	ra, rb := a, b
	ra.Status, rb.Status = "resolved", "resolved"
	ra.EndsAt, rb.EndsAt = &start, &start
	var mu sync.Mutex
	var total counts
	store.afterCommit = func(got Scope, at time.Time, delta map[string]counts) {
		mu.Lock()
		defer mu.Unlock()
		if got != scope || at.IsZero() {
			t.Error("lost scope or time")
		}
		c := delta["Down"]
		total.Firing += c.Firing
		total.NewJobs += c.NewJobs
		total.Resolved += c.Resolved
	}
	bad := a
	bad.Status = "invalid"
	bad.Fingerprint = "z"
	if err := store.SaveAlerts(ctx, scope, []Alert{a, bad}); err == nil || total != (counts{}) {
		t.Fatal("counted uncommitted batch")
	}
	requireNoPostgresJob(t, ctx, store, scope)
	if err := store.SaveAlerts(ctx, scope, []Alert{rb, a, b, ra}); err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	for n := range 8 {
		wg.Go(func() {
			items := []Alert{a, b}
			if n%2 == 1 {
				items = []Alert{b, a}
			}
			if err := store.SaveAlerts(ctx, scope, items); err != nil {
				t.Error(err)
			}
		})
	}
	wg.Wait()
	if total != (counts{Firing: 18, Resolved: 2, NewJobs: 1}) {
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
	store.batchWrite = true
	scope := Scope{Source: source, Service: "worker", Environment: "staging", Version: "v1"}
	item := Alert{Fingerprint: "one", Name: "Down", Status: "firing", Severity: "high", StartsAt: time.Now()}
	var changes []counts
	store.afterCommit = func(_ Scope, _ time.Time, delta map[string]counts) {
		page, err := store.ListAlerts(ctx, scope, AlertFilter{})
		if err != nil || len(page.Items) != 1 || page.Items[0].Dispatch != "pending" {
			t.Fatalf("uncommitted alert at notify: %v %v", page, err)
		}
		changes = append(changes, delta[item.Name])
	}
	bad := item
	bad.Status = "bad"
	if err := store.SaveAlerts(ctx, scope, []Alert{bad}); err == nil || len(changes) > 0 {
		t.Fatal("published rejected single statement")
	}
	for range 2 {
		if err := store.SaveAlerts(ctx, scope, []Alert{item}); err != nil {
			t.Fatal(err)
		}
	}
	if len(changes) != 2 || changes[0] != (counts{Firing: 1, NewJobs: 1}) || changes[1] != (counts{Firing: 1}) {
		t.Fatalf("invalid single-statement counts: %v", changes)
	}
}

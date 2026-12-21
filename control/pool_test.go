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
	p.notify(cold.scope, 1)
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
		total = total.plus(delta["Down"])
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
	if total != (counts{Firing: 18, Resolved: 2, NewJobs: 1, NewInstances: 2}) {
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
	if len(changes) != 2 || changes[0] != (counts{Firing: 1, NewJobs: 1, NewInstances: 1}) || changes[1] != (counts{Firing: 1}) {
		t.Fatalf("invalid single-statement counts: %v", changes)
	}
}

func TestCommitWakeupsMatchAvailableWork(t *testing.T) {
	hot, cold := testConfig(), testConfig()
	cold.scope.Service = "cold"
	p := newPool([]config{hot, cold}, tuning{workers: 4, perRoute: 3}, nil, nil)
	for _, test := range []struct {
		jobs       uint64
		busy, want int
	}{{1, 0, 1}, {20, 0, 3}, {20, 2, 1}, {1, 3, 0}} {
		p.routes[0].busy = test.busy
		p.notify(hot.scope, test.jobs)
		if got := len(p.wake); got != test.want {
			t.Fatalf("work=%d busy=%d got=%d", test.jobs, test.busy, got)
		}
		for range test.want {
			<-p.wake
		}
	}
	// A saturated hot service cannot consume the reserved cold slot.
	p.notify(cold.scope, 1)
	route, _, _ := p.take(time.Now())
	if route == nil || route.scope != cold.scope || len(p.wake) != 1 {
		t.Fatal("cold wake lost")
	}
}

func TestIndependentBatchMatchesSerial(t *testing.T) {
	ctx, s, source := testPostgresStore(t)
	scope := Scope{source, "worker", "staging", "v2"}
	at := time.Date(2026, 12, 1, 15, 0, 0, 123456999, time.FixedZone("east", 8*3600))
	end := at.Add(999 * time.Nanosecond)
	for _, batch := range []bool{false, true} {
		s.batchWrite = batch
		scope.Service = map[bool]string{false: "serial", true: "batched"}[batch]
		a := Alert{Name: "Down", Fingerprint: "same", StartsAt: at, Status: "firing", Severity: "low", EndsAt: &end}
		b := a
		b.Name, b.Severity, b.StartsAt, b.EndsAt = "High", "critical", at.Add(time.Nanosecond), nil
		fresh := a
		fresh.Fingerprint = "distinct"
		var notices []uint64
		s.wake = func(_ Scope, n uint64) { notices = append(notices, n) }
		var deltas []map[string]counts
		s.afterCommit = func(_ Scope, _ time.Time, d map[string]counts) { deltas = append(deltas, d) }
		if err := s.SaveAlerts(ctx, scope, []Alert{b, a, fresh}); err != nil {
			t.Fatal(err)
		}
		a.Name, a.Severity = "Changed", "medium"
		if err := s.SaveAlerts(ctx, scope, []Alert{a, b, fresh}); err != nil {
			t.Fatal(err)
		}
		if len(notices) != 1 || notices[0] != 3 || len(deltas) != 2 ||
			deltas[0]["Down"] != (counts{Firing: 2, NewInstances: 2, NewJobs: 2}) ||
			deltas[0]["High"] != (counts{Firing: 1, NewInstances: 1, NewJobs: 1}) ||
			deltas[1]["Changed"] != (counts{Firing: 1}) {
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

package postgres

import (
	"context"
	"fmt"
	"strings"
	"sync"
	"testing"
	"time"

	"opspilot/control/internal/event"
	"opspilot/control/internal/intake"
	"opspilot/control/internal/routing"
	"opspilot/control/internal/testkit"
)

func TestEventExpiryAtDeadline(t *testing.T) {
	c := testkit.EventRoute()
	set, err := event.ReadPolicies(strings.NewReader(testkit.ValidRules), []routing.Route{c})
	if err != nil {
		t.Fatal(err)
	}
	p := *set[c.Scope].Policies["Backlog"]
	first := time.Unix(1, 999)
	e := &eventState{policy: p, deadline: first.Add(30 * time.Second), active: 1}
	b := eventBatch{now: e.deadline.Add(-1)}
	b.expire(e)
	if e.sealed != nil {
		t.Fatal("early expiry")
	}
	b.now = e.deadline
	b.expire(e)
	b.expire(e)
	if e.sealed == nil || b.expired != 1 || b.jobs != 1 {
		t.Fatal("expected single job at deadline")
	}
}

func eventFixture(t *testing.T) (*Store, routing.Route) {
	t.Helper()
	pool := migrationPool(t)
	s := &Store{pool: pool, writers: make(chan struct{}, 12), BatchWrite: true}
	c := testkit.EventRoute()
	if err := bootstrapStore(t.Context(), pool); err != nil {
		t.Fatal(err)
	}
	if err := s.BindRoutes(t.Context(), []routing.Route{c}); err != nil {
		t.Fatal(err)
	}
	configureFixture(t, s, c, testkit.ValidRules)
	return s, c
}
func configureFixture(t *testing.T, s *Store, c routing.Route, raw string) {
	t.Helper()
	var set event.Config
	if raw != "" {
		var err error
		set, err = event.ReadPolicies(strings.NewReader(raw), []routing.Route{c})
		if err != nil {
			t.Fatal(err)
		}
	}
	if err := s.ConfigureEvents(t.Context(), []routing.Route{c}, set); err != nil {
		t.Fatal(err)
	}
}

func signalAlert(id string) intake.Alert {
	return intake.Alert{Name: "Backlog", Fingerprint: id, StartsAt: time.Unix(1760000000, 999).UTC(), Status: "firing", Severity: "medium"}
}
func recovery(a intake.Alert) intake.Alert {
	end := a.StartsAt.Add(time.Second)
	a.Status = "resolved"
	a.EndsAt = &end
	return a
}
func dbAssert(t *testing.T, s *Store, query string, args ...any) {
	t.Helper()
	var ok bool
	if err := s.pool.QueryRow(t.Context(), "SELECT "+query, args...).Scan(&ok); err != nil || !ok {
		t.Fatalf("assertion %s: %v", query, err)
	}
}
func saveSignals(t *testing.T, s *Store, c routing.Route, items ...intake.Alert) {
	t.Helper()
	if err := s.SaveAlerts(t.Context(), c.Scope, items); err != nil {
		t.Fatal(err)
	}
}

func TestEventConcurrency(t *testing.T) {
	s, c := eventFixture(t)
	other := &Store{pool: s.pool, BatchWrite: false, writers: make(chan struct{}, 12)}
	configureFixture(t, other, c, testkit.ValidRules)
	ctx, cancel := context.WithTimeout(t.Context(), 20*time.Second)
	defer cancel()
	var mu sync.Mutex
	var total intake.Counts
	s.AfterCommit = func(_ routing.Scope, _ time.Time, d map[string]intake.Counts) {
		mu.Lock()
		defer mu.Unlock()
		total = total.Plus(d["Backlog"])
	}
	other.AfterCommit = s.AfterCommit
	var wg sync.WaitGroup
	start := make(chan struct{})
	for i := range 32 {
		wg.Go(func() {
			<-start
			writer := []*Store{s, other}[i%2]
			a, b := signalAlert(fmt.Sprint(i)), signalAlert(fmt.Sprint((i+1)%32))
			if i%2 == 0 {
				a, b = b, a
			}
			if err := writer.SaveAlerts(ctx, c.Scope, []intake.Alert{a, b, a}); err != nil {
				t.Error(err)
			}
		})
	}
	close(start)
	wg.Wait()
	if total != (intake.Counts{Firing: 96, NewInstances: 32, NewMembers: 32, NewEvents: 1, NewJobs: 1}) {
		t.Fatal(total)
	}
	dbAssert(t, s, "count(*)=1 AND min(active_count)=32 AND min(total_count)=32 AND min(revision)=32 FROM opspilot_control.events")
	dbAssert(t, s, "count(*)=32 FROM opspilot_control.event_alerts")
	dbAssert(t, s, "count(*)=33 FROM opspilot_control.event_timeline")
	dbAssert(t, s, "count(*)=1 AND min(ticket_reason)='threshold' AND min(event_revision)=2 FROM opspilot_control.incident_jobs")
}

func TestEventExactOccurrenceLookup(t *testing.T) {
	s, c := eventFixture(t)
	middle := signalAlert("m")
	earlier, next := middle, middle
	earlier.StartsAt = middle.StartsAt.Add(-time.Nanosecond)
	next.StartsAt = middle.StartsAt.Add(time.Nanosecond)
	saveSignals(t, s, c, signalAlert("a"), next, middle, earlier, signalAlert("z"))
	// Updates include both sides of the microsecond boundary, adjacent
	// fingerprints at exactly the same time and replays in the same batch.
	next.Severity = "high"
	saveSignals(t, s, c, next, recovery(middle), earlier, recovery(middle), signalAlert("a"), signalAlert("z"))
	dbAssert(t, s, "count(*)=1 AND min(total_count)=5 AND min(active_count)=4 AND min(revision)=7 FROM opspilot_control.events")
	tick, ns := timeParts(middle.StartsAt)
	dbAssert(t, s, `count(*)=5 AND bool_and((status='resolved')=(fingerprint='m' AND starts_at=$1 AND starts_at_ns=$2))
        AND bool_and((severity='high')=(fingerprint='m' AND starts_at=$3 AND starts_at_ns=0)) FROM opspilot_control.alerts`,
		tick, ns, next.StartsAt)
	dbAssert(t, s, "count(*)=1 FROM opspilot_control.incident_jobs")
}

func TestEventLifecycle(t *testing.T) {
	s, c := eventFixture(t)
	a := signalAlert("a")
	b := a
	b.Name = "Errors"
	b.StartsAt = b.StartsAt.Add(1)
	early := signalAlert("never")
	saveSignals(t, s, c, recovery(early), early, a, a, b, b, recovery(a), a)
	dbAssert(t, s, "total_count=2 AND active_count=1 AND revision=3 AND sealed_at IS NULL FROM opspilot_control.events")
	dbAssert(t, s, "count(*)=3 FROM opspilot_control.alerts")
	high := b
	high.Severity = "critical"
	saveSignals(t, s, c, high, high, recovery(b), recovery(b), b)
	dbAssert(t, s, "total_count=2 AND active_count=0 AND peak_severity='critical' AND revision=5 AND resolved_at IS NOT NULL AND seal_reason='resolved' FROM opspilot_control.events")
	dbAssert(t, s, "count(*)=1 AND min(trigger_severity)='medium' AND min(trigger_name)='Errors' FROM opspilot_control.incident_jobs")
	x := signalAlert("new")
	late := x
	late.StartsAt = late.StartsAt.Add(30*time.Second + 1)
	single := signalAlert("single")
	single.Name = "Single"
	saveSignals(t, s, c, x, late, single)
	dbAssert(t, s, "count(*)=2 AND sum(total_count)=3 FROM opspilot_control.events")
	dbAssert(t, s, "count(*)=2 FROM opspilot_control.incident_jobs WHERE event_id IS NULL")
	dbAssert(t, s, "count(*)=1 FROM opspilot_control.event_timeline WHERE action='member_excluded'")
	disk := signalAlert("disk")
	disk.Name = "Disk"
	saveSignals(t, s, c, disk, disk)
	dbAssert(t, s, "count(*)=3 FROM opspilot_control.incident_jobs")
	disk.Severity = "high"
	saveSignals(t, s, c, disk, disk)
	dbAssert(t, s, "count(*)=1 FROM opspilot_control.incident_jobs WHERE ticket_reason='high'")
	saveSignals(t, s, c, recovery(x))
	dbAssert(t, s, "count(*)=4 FROM opspilot_control.incident_jobs")
}

func TestEventRollbackAndRestart(t *testing.T) {
	s, c := eventFixture(t)
	ctx := t.Context()
	a := signalAlert("a")
	bad := signalAlert("bad")
	if _, err := s.pool.Exec(ctx, "ALTER TABLE opspilot_control.event_timeline ADD CONSTRAINT injected CHECK (action<>'ticket_requested')"); err != nil {
		t.Fatal(err)
	}
	var woke bool
	s.Wake = func(routing.Scope, uint64) { woke = true }
	s.AfterCommit = func(routing.Scope, time.Time, map[string]intake.Counts) { woke = true }
	if err := s.SaveAlerts(ctx, c.Scope, []intake.Alert{a, bad}); err == nil || woke {
		t.Fatal("expected rollback", err, woke)
	}
	dbAssert(t, s, "count(*)=0 FROM opspilot_control.alerts")
	if _, err := s.pool.Exec(ctx, "ALTER TABLE opspilot_control.event_timeline DROP CONSTRAINT injected"); err != nil {
		t.Fatal(err)
	}
	saveSignals(t, s, c, a)
	set, _ := event.ReadPolicies(strings.NewReader(strings.Replace(testkit.ValidRules, "30", "31", 1)), []routing.Route{c})
	if err := s.ConfigureEvents(ctx, []routing.Route{c}, set); err == nil {
		t.Fatal("silently changed policy")
	}
	configureFixture(t, s, c, strings.Replace(testkit.ValidRules, `"revision":1`, `"revision":2`, 1))
	b := signalAlert("b")
	saveSignals(t, s, c, a, b)
	dbAssert(t, s, "count(*)=2 AND sum(total_count)=2 AND count(sealed_at)=1 FROM opspilot_control.events")
	c.Scope.Version = "v2"
	configureFixture(t, s, c, strings.Replace(testkit.ValidRules, `"revision":1`, `"revision":2`, 1))
	saveSignals(t, s, c, signalAlert("c"), recovery(b))
	configureFixture(t, s, c, "")
	saveSignals(t, s, c, a, signalAlert("unmatched"))
	dbAssert(t, s, "count(*)=3 AND count(sealed_at)=3 AND sum(active_count)=2 FROM opspilot_control.events")
	if _, err := s.pool.Exec(ctx, "UPDATE opspilot_control.events SET opened_at=now()-interval '35 seconds',accept_until=now()-interval '5 seconds'"); err != nil {
		t.Fatal(err)
	}
	for _, want := range []int{2, 0} {
		if n, err := s.sweep(ctx, c.Scope); err != nil || n != want {
			t.Fatal(n, err)
		}
	}
	dbAssert(t, s, "count(*)=3 AND count(*) FILTER (WHERE ticket_reason='expiry')=2 FROM opspilot_control.incident_jobs")
}

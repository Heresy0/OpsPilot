package main

import (
	"context"
	"fmt"
	"strings"
	"sync"
	"testing"
	"time"
)

const validRules = `{"routes":[{"source":"monitor","service":"search","environment":"staging","policies":[
{"policy":"indexing","revision":1,"rules":["Backlog","Errors"],"window_seconds":30,"ticket_mode":"threshold","min_active_instances":2,"on_expiry":"ticket_if_active"},
{"policy":"disk","revision":1,"rules":["Disk"],"window_seconds":30,"ticket_mode":"record_only"}]}]}`

func eventRegistration() config {
	return config{tenant: "demo", owner: "worker", scope: Scope{"monitor", "search", "staging", "v1"}, alertName: "Backlog", additionalAlertNames: map[string]struct{}{"Errors": {}, "Disk": {}, "Single": {}}}
}
func TestEventPolicy(t *testing.T) {
	cfg := []config{eventRegistration()}
	parse := func(file string) (eventConfig, error) { return readPolicies(strings.NewReader(file), cfg) }
	set, err := parse(validRules)
	if err != nil {
		t.Fatal(err)
	}
	p := *set[cfg[0].scope].policies["Backlog"]
	for _, v := range [][2]string{{"monitor", "other"}, {"Errors", "Backlog"}, {"Disk", "Backlog"}, {"Backlog", "Foreign"}, {"disk", "indexing"}, {"30", "29"}, {"30", "901"}, {":2,", ":1,"}, {":2,", ":101,"}, {"ticket_if_active", "ignored"}, {"threshold", "record_only"}, {`"policy":`, `"owner":"user","policy":`}, {`["Disk"]`, "[]"}, {"revision\":1", "revision\":0"}, {"record_only", "immediate2"}} {
		if _, err := parse(strings.Replace(validRules, v[0], v[1], 1)); err == nil {
			t.Errorf("accepted %v", v)
		}
	}
	for _, test := range []struct {
		level   string
		active  int
		expired bool
		want    string
	}{
		{"critical", 1, false, "critical"}, {"high", 1, false, "high"}, {"unknown", 1, false, "unknown"}, {"low", 1, false, ""}, {"medium", 2, false, "threshold"}, {"medium", 1, true, "expiry"}, {"medium", 0, true, ""},
	} {
		if got := p.ticket(test.level, test.active, test.expired); got != test.want {
			t.Errorf("%v => %s", test, got)
		}
	}
	first := time.Unix(1, 999)
	if !p.accepts(first.Add(30*time.Second), first, first) || p.accepts(first.Add(-30*time.Second-1), first, first) {
		t.Fatal("source window")
	}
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
	p.Mode = "immediate"
	if p.ticket("medium", 1, false) != "immediate" {
		t.Fatal("immediate")
	}
	p.Mode = "record_only"
	if p.ticket("medium", 20, false) != "" || p.ticket("unknown", 1, false) != "unknown" {
		t.Fatal("record_only")
	}
	t.Setenv("OPSPILOT_EVENT_MODE", "off")
	t.Setenv("OPSPILOT_EVENT_RULES_FILE", "nonexistent")
	if rules, err := loadEvents(cfg); err != nil || len(rules) != 0 {
		t.Fatal("off requires no policy file")
	}
	t.Setenv("OPSPILOT_EVENT_MODE", "active")
	if _, err := loadEvents(cfg); err == nil {
		t.Fatal("missing rules accepted")
	}
}

// The detail and snapshot consumers both accept up to 64 rules per policy,
// including when Redis is disabled and the route has additional independent rules.
func TestEventPolicyRuleLimit(t *testing.T) {
	cfg := eventRegistration()
	rules := make([]string, 0, maxRules+1)
	for i := 0; i <= maxRules; i++ {
		name := fmt.Sprintf("signal%d", i)
		cfg.additionalAlertNames[name] = struct{}{}
		rules = append(rules, fmt.Sprintf("%q", name))
	}
	for _, n := range []int{maxRules, maxRules + 1} {
		file := strings.Replace(validRules, `"Backlog","Errors"`, strings.Join(rules[:n], ","), 1)
		_, err := readPolicies(strings.NewReader(file), []config{cfg})
		if (err == nil) != (n == maxRules) {
			t.Fatalf("rule count %d: %v", n, err)
		}
	}
}

func eventFixture(t *testing.T) (*PostgresStore, config) {
	t.Helper()
	pool := migrationPool(t)
	s := &PostgresStore{pool: pool, writers: make(chan struct{}, 12), batchWrite: true}
	c := eventRegistration()
	if err := bootstrapStore(t.Context(), pool); err != nil {
		t.Fatal(err)
	}
	if err := s.bindRoutes(t.Context(), []config{c}); err != nil {
		t.Fatal(err)
	}
	configureFixture(t, s, c, validRules)
	return s, c
}
func configureFixture(t *testing.T, s *PostgresStore, c config, raw string) {
	t.Helper()
	var set eventConfig
	if raw != "" {
		var err error
		set, err = readPolicies(strings.NewReader(raw), []config{c})
		if err != nil {
			t.Fatal(err)
		}
	}
	if err := s.configureEvents(t.Context(), []config{c}, set); err != nil {
		t.Fatal(err)
	}
}

func signalAlert(id string) Alert {
	return Alert{Name: "Backlog", Fingerprint: id, StartsAt: time.Unix(1760000000, 999).UTC(), Status: "firing", Severity: "medium"}
}
func recovery(a Alert) Alert {
	end := a.StartsAt.Add(time.Second)
	a.Status = "resolved"
	a.EndsAt = &end
	return a
}
func dbAssert(t *testing.T, s *PostgresStore, query string, args ...any) {
	t.Helper()
	var ok bool
	if err := s.pool.QueryRow(t.Context(), "SELECT "+query, args...).Scan(&ok); err != nil || !ok {
		t.Fatalf("assertion %s: %v", query, err)
	}
}
func saveSignals(t *testing.T, s *PostgresStore, c config, items ...Alert) {
	t.Helper()
	if err := s.SaveAlerts(t.Context(), c.scope, items); err != nil {
		t.Fatal(err)
	}
}

func TestEventConcurrency(t *testing.T) {
	s, c := eventFixture(t)
	other := &PostgresStore{pool: s.pool, batchWrite: false, writers: make(chan struct{}, 12)}
	configureFixture(t, other, c, validRules)
	ctx, cancel := context.WithTimeout(t.Context(), 20*time.Second)
	defer cancel()
	var mu sync.Mutex
	var total counts
	s.afterCommit = func(_ Scope, _ time.Time, d map[string]counts) {
		mu.Lock()
		defer mu.Unlock()
		total = total.plus(d["Backlog"])
	}
	other.afterCommit = s.afterCommit
	var wg sync.WaitGroup
	start := make(chan struct{})
	for i := range 32 {
		wg.Go(func() {
			<-start
			writer := []*PostgresStore{s, other}[i%2]
			a, b := signalAlert(fmt.Sprint(i)), signalAlert(fmt.Sprint((i+1)%32))
			if i%2 == 0 {
				a, b = b, a
			}
			if err := writer.SaveAlerts(ctx, c.scope, []Alert{a, b, a}); err != nil {
				t.Error(err)
			}
		})
	}
	close(start)
	wg.Wait()
	if total != (counts{Firing: 96, NewInstances: 32, NewMembers: 32, NewEvents: 1, NewJobs: 1}) {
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
	s.wake = func(Scope, uint64) { woke = true }
	s.afterCommit = func(Scope, time.Time, map[string]counts) { woke = true }
	if err := s.SaveAlerts(ctx, c.scope, []Alert{a, bad}); err == nil || woke {
		t.Fatal("expected rollback", err, woke)
	}
	dbAssert(t, s, "count(*)=0 FROM opspilot_control.alerts")
	if _, err := s.pool.Exec(ctx, "ALTER TABLE opspilot_control.event_timeline DROP CONSTRAINT injected"); err != nil {
		t.Fatal(err)
	}
	saveSignals(t, s, c, a)
	set, _ := readPolicies(strings.NewReader(strings.Replace(validRules, "30", "31", 1)), []config{c})
	if err := s.configureEvents(ctx, []config{c}, set); err == nil {
		t.Fatal("silently changed policy")
	}
	configureFixture(t, s, c, strings.Replace(validRules, `"revision":1`, `"revision":2`, 1))
	b := signalAlert("b")
	saveSignals(t, s, c, a, b)
	dbAssert(t, s, "count(*)=2 AND sum(total_count)=2 AND count(sealed_at)=1 FROM opspilot_control.events")
	c.scope.Version = "v2"
	configureFixture(t, s, c, strings.Replace(validRules, `"revision":1`, `"revision":2`, 1))
	saveSignals(t, s, c, signalAlert("c"), recovery(b))
	configureFixture(t, s, c, "")
	saveSignals(t, s, c, a, signalAlert("unmatched"))
	dbAssert(t, s, "count(*)=3 AND count(sealed_at)=3 AND sum(active_count)=2 FROM opspilot_control.events")
	if _, err := s.pool.Exec(ctx, "UPDATE opspilot_control.events SET opened_at=now()-interval '35 seconds',accept_until=now()-interval '5 seconds'"); err != nil {
		t.Fatal(err)
	}
	for _, want := range []int{2, 0} {
		if n, err := s.sweep(ctx, c.scope); err != nil || n != want {
			t.Fatal(n, err)
		}
	}
	dbAssert(t, s, "count(*)=3 AND count(*) FILTER (WHERE ticket_reason='expiry')=2 FROM opspilot_control.incident_jobs")
}

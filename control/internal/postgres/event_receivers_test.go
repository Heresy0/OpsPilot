package postgres

import (
	"context"
	"strings"
	"testing"
	"time"

	"opspilot/control/internal/event"
	"opspilot/control/internal/intake"
	"opspilot/control/internal/routing"
	"opspilot/control/internal/testkit"
)

// Run both modes against the same database, without sharing configuration,
// member stats or the intake queue. In particular the off receiver must not
// treat an empty history at startup as permission to update future members.
func TestReceiverModeChanges(t *testing.T) {
	for _, tc := range []struct {
		name                                    string
		offFirst, history, same, cutover, batch bool
	}{
		{name: "off-first", offFirst: true, batch: true},
		{name: "active-first", batch: true},
		{name: "off-first-serial", offFirst: true},
		{name: "history-off-first", history: true, offFirst: true, batch: true},
		{name: "history-active-first", history: true, batch: true},
		{name: "both-active", same: true, batch: true},
		{name: "stop-then-off", cutover: true, batch: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, pool, c := t.Context(), migrationPool(t), testkit.EventRoute()
			if err := bootstrapStore(ctx, pool); err != nil {
				t.Fatal(err)
			}
			start := func(rules string) *Store {
				s := &Store{pool: pool, BatchWrite: tc.batch, writers: make(chan struct{}, 4)}
				if err := s.BindRoutes(ctx, []routing.Route{c}); err != nil {
					t.Fatal(err)
				}
				configureFixture(t, s, c, rules)
				return s
			}
			if tc.history {
				old := start(testkit.ValidRules)
				a := signalAlert("old")
				saveSignals(t, old, c, a, recovery(a))
			}
			var peer *Store
			if tc.offFirst {
				peer = start("")
			}
			active := start(testkit.ValidRules)
			if tc.same {
				peer = start(testkit.ValidRules)
			} else if !tc.offFirst && !tc.cutover {
				peer = start("")
			}
			// Separate groups for threshold and record_only. Neither tickets
			// a single medium alert, both must ticket its critical upgrade.
			a, b := signalAlert("threshold"), signalAlert("record")
			b.Name = "Disk"
			saveSignals(t, active, c, a, b)
			dbAssert(t, active, "count(*)=0 FROM opspilot_control.incident_jobs")
			if tc.cutover {
				peer = start("")
				active = start("") // only disabled processes remain
			}
			for _, urgent := range []intake.Alert{a, b} {
				urgent.Severity = "critical"
				saveSignals(t, peer, c, urgent)
				dbAssert(t, peer, `count(*)=1 AND bool_and(j.ticket_reason='critical' AND j.event_revision=e.revision
                    AND j.trigger_severity='critical' AND e.severity='critical' AND e.active_count=1)
                    FROM opspilot_control.alerts a JOIN opspilot_control.event_alerts m ON m.alert_id=a.id
                    JOIN opspilot_control.events e ON e.id=m.event_id
                    JOIN opspilot_control.incident_jobs j ON j.event_id=e.id AND j.alert_id=a.id
                    WHERE a.fingerprint=$1`, urgent.Fingerprint)
				saveSignals(t, peer, c, urgent, recovery(urgent))
				dbAssert(t, peer, `a.status='resolved' AND e.status='resolved' AND e.active_count=0
                    AND e.sealed_at IS NOT NULL AND e.peak_severity='critical'
                    FROM opspilot_control.alerts a JOIN opspilot_control.event_alerts m ON m.alert_id=a.id
                    JOIN opspilot_control.events e ON e.id=m.event_id WHERE a.fingerprint=$1`, urgent.Fingerprint)
				saveSignals(t, active, c, recovery(urgent), urgent)
			}
			// Force the deadlines in the isolated fixture. An unraised group
			// recovered through the peer must never produce an expiry ticket.
			if !tc.cutover {
				quiet := signalAlert("quiet")
				saveSignals(t, active, c, quiet)
				saveSignals(t, peer, c, recovery(quiet))
			}
			expireReceiverEvents(t, peer, c)
			dbAssert(t, peer, `count(*)=2 AND bool_and(ticket_reason='critical') FROM opspilot_control.incident_jobs`)
			dbAssert(t, peer, `count(*)=2 FROM opspilot_control.event_timeline WHERE action='severity_changed'`)
			dbAssert(t, peer, `count(*)=0 FROM opspilot_control.events WHERE status<>'resolved' OR active_count<>0`)
			// A lost receipt must still replay the original immutable job.
			j, err := peer.Claim(ctx, c.Scope, time.Minute)
			if err != nil || j == nil {
				t.Fatal(j, err)
			}
			now := time.Unix(1, 0)
			if err = peer.Fail(ctx, j.ID, j.LeaseToken, "lost", &now); err != nil {
				t.Fatal(err)
			}
			retry, err := active.Claim(ctx, c.Scope, time.Minute)
			if err != nil || retry == nil || retry.ID != j.ID || retry.EventReference != j.EventReference || retry.Alert.Severity != "critical" || retry.Attempt != 2 {
				t.Fatal("changed job on replay", retry, err)
			}
		})
	}
}

func expireReceiverEvents(t *testing.T, s *Store, c routing.Route) {
	t.Helper()
	ctx := t.Context()
	if _, err := s.pool.Exec(ctx, `UPDATE opspilot_control.events SET opened_at=now()-interval '35 seconds',
        accept_until=now()-interval '5 seconds'`); err != nil {
		t.Fatal(err)
	}
	if _, err := s.sweep(ctx, c.Scope); err != nil {
		t.Fatal(err)
	}
	if n, err := s.sweep(ctx, c.Scope); err != nil || n != 0 {
		t.Fatal(n, err)
	}
}

func TestReceiverOffKeepsFutureDeadlines(t *testing.T) {
	active, c := eventFixture(t)
	off := &Store{pool: active.pool, writers: make(chan struct{}, 2), BatchWrite: true}
	configureFixture(t, off, c, "")
	a, b := signalAlert("live"), signalAlert("record")
	b.Name = "Disk"
	saveSignals(t, active, c, a, b)
	if _, err := active.pool.Exec(t.Context(), `UPDATE opspilot_control.events SET
        opened_at=now()-interval '35 seconds',accept_until=now()-interval '5 seconds'`); err != nil {
		t.Fatal(err)
	}
	// Only the receiver that started in off mode is running at expiry.
	ctx, cancel := context.WithCancel(t.Context())
	done := make(chan struct{})
	go func() { defer close(done); off.SweepEvents(ctx) }()
	defer func() { cancel(); <-done }()
	until := time.Now().Add(4 * time.Second)
	for {
		var n int
		if err := off.pool.QueryRow(ctx, "SELECT count(*) FROM opspilot_control.events WHERE sealed_at IS NOT NULL").Scan(&n); err != nil {
			t.Fatal(err)
		}
		if n == 2 {
			break
		}
		if time.Now().After(until) {
			t.Fatal("disabled receiver did not sweep new history")
		}
		time.Sleep(20 * time.Millisecond)
	}
	dbAssert(t, off, `count(*)=1 AND min(ticket_reason)='expiry' FROM opspilot_control.incident_jobs`)
	saveSignals(t, off, c, recovery(a), recovery(b))
	dbAssert(t, off, `count(*)=2 AND bool_and(active_count=0) FROM opspilot_control.events`)
}

func TestReceiverMixedBatchIsAtomic(t *testing.T) {
	active, c := eventFixture(t)
	off := &Store{pool: active.pool, writers: make(chan struct{}, 2), BatchWrite: true}
	configureFixture(t, off, c, "")
	member := signalAlert("middle")
	saveSignals(t, active, c, member)
	urgent := member
	urgent.Name, urgent.Severity = "Single", "critical" // membership follows identity, not the new rule name
	independent := signalAlert("ahead")
	items := []intake.Alert{urgent, independent, signalAlert("trailing")}
	var commits int
	var delta intake.Counts
	off.AfterCommit = func(_ routing.Scope, _ time.Time, d map[string]intake.Counts) {
		commits++
		for _, v := range d {
			delta = delta.Plus(v)
		}
	}
	ctx := t.Context()
	if _, err := off.pool.Exec(ctx, `ALTER TABLE opspilot_control.event_timeline ADD CONSTRAINT reject_upgrade CHECK(action<>'severity_changed')`); err != nil {
		t.Fatal(err)
	}
	if err := off.SaveAlerts(ctx, c.Scope, items); err == nil || commits != 0 {
		t.Fatal("partial acceptance", err, commits)
	}
	dbAssert(t, off, "count(*)=1 AND min(severity)='medium' FROM opspilot_control.alerts")
	dbAssert(t, off, "count(*)=0 FROM opspilot_control.incident_jobs")
	if _, err := off.pool.Exec(ctx, "ALTER TABLE opspilot_control.event_timeline DROP CONSTRAINT reject_upgrade"); err != nil {
		t.Fatal(err)
	}
	saveSignals(t, off, c, items...)
	if commits != 1 || delta != (intake.Counts{Firing: 3, NewInstances: 2, NewJobs: 3}) {
		t.Fatal(commits, delta)
	}
	saveSignals(t, active, c, items...)
	dbAssert(t, off, `count(*)=3 AND count(event_id)=1 AND count(*) FILTER(WHERE ticket_reason='critical'
        AND trigger_name='Backlog')=1 FROM opspilot_control.incident_jobs`)
	dbAssert(t, off, "count(*)=1 AND min(total_count)=1 FROM opspilot_control.events")
	// An unowned legacy receiver cannot silently overwrite another route's member.
	legacy := &Store{pool: active.pool, writers: make(chan struct{}, 1)}
	if err := legacy.SaveAlerts(ctx, c.Scope, []intake.Alert{recovery(urgent)}); err == nil {
		t.Fatal("ownerless update")
	}
	dbAssert(t, off, "count(*)=3 AND bool_and(status='firing') FROM opspilot_control.alerts")
}

// Hold a first firing uncommitted until the peer is waiting on its unique
// key. A membership test in the original statement snapshot would miss it.
func TestReceiverWaitsForConcurrentMembership(t *testing.T) {
	active, c := eventFixture(t)
	off := &Store{pool: active.pool, writers: make(chan struct{}, 2), BatchWrite: true}
	configureFixture(t, off, c, "")
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	first := signalAlert("in-flight")
	tx, err := active.pool.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback(ctx)
	occurrences, err := reserveOccurrences(ctx, tx, c.Scope, []intake.Alert{first})
	if err != nil {
		t.Fatal(err)
	}
	b := eventBatch{scope: c.Scope, route: active.events[c.Scope], now: time.Now(), delta: map[string]intake.Counts{}}
	events := map[string]*eventState{}
	if err = b.apply(first, occurrences[keyFor(first)], map[string]*eventState{}, events); err != nil {
		t.Fatal(err)
	}
	if err = tx.SendBatch(ctx, &b.sql).Close(); err != nil {
		t.Fatal(err)
	}
	urgent := first
	urgent.Severity = "critical"
	result := make(chan error, 1)
	go func() { result <- off.SaveAlerts(ctx, c.Scope, []intake.Alert{urgent}) }()
	for {
		var waiting bool
		if err = tx.QueryRow(ctx, `SELECT EXISTS(SELECT FROM pg_locks WHERE NOT granted
            AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))`).Scan(&waiting); err != nil {
			t.Fatal(err)
		}
		if waiting {
			break
		}
		select {
		case err := <-result:
			t.Fatal("did not wait for first insert", err)
		case <-time.After(10 * time.Millisecond):
		}
	}
	if err = tx.Commit(ctx); err != nil {
		t.Fatal(err)
	}
	if err = <-result; err != nil {
		t.Fatal(err)
	}
	dbAssert(t, off, "count(*)=1 AND min(ticket_reason)='critical' AND count(event_id)=1 FROM opspilot_control.incident_jobs")
	dbAssert(t, off, "count(*)=1 AND min(active_count)=1 AND min(severity)='critical' FROM opspilot_control.events")
}

func TestReceiverRejectsInconsistentHistory(t *testing.T) {
	s, c := eventFixture(t)
	saveSignals(t, s, c, signalAlert("history"))
	for _, change := range []string{"severity='critical'", "status='resolved',ends_at=now(),ends_at_ns=0"} {
		if _, err := s.pool.Exec(t.Context(), "UPDATE opspilot_control.alerts SET "+change); err != nil {
			t.Fatal(err)
		}
		for _, policies := range []event.Config{nil, s.events} {
			peer := &Store{pool: s.pool}
			err := peer.ConfigureEvents(t.Context(), []routing.Route{c}, policies)
			if err == nil || !strings.Contains(err.Error(), "event membership inconsistent") || len(peer.events) != 0 {
				t.Fatal("unsafe startup", err)
			}
		}
		dbAssert(t, s, "sealed_at IS NULL AND revision=1 FROM opspilot_control.events")
		dbAssert(t, s, "count(*)=0 FROM opspilot_control.incident_jobs")
	}
}

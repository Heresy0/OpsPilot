package postgres

import (
	"fmt"
	"sync"
	"testing"
	"time"

	"opspilot/control/internal/intake"
	"opspilot/control/internal/routing"
	"opspilot/control/internal/testkit"
)

func TestMemberStatsOnlyExactCommittedRevision(t *testing.T) {
	cache := &memberStatsCache{}
	source := &eventState{id: "e", revision: 2, levels: map[string]int{"high": 3}, ticketed: true,
		first: time.Unix(0, 1), last: time.Unix(0, 999)}
	remember := func() { cache.remember(map[string]*eventState{source.id: source}) }
	remember()
	source.levels["high"] = 99
	probe := &eventState{id: "e", revision: 2}
	if !cache.load(probe) || probe.levels["high"] != 3 || !probe.ticketed || !probe.last.Equal(source.last) {
		t.Fatal("cached member levels changed")
	}
	probe.levels["high"] = -1
	if !cache.load(probe) || probe.levels["high"] != 3 {
		t.Fatal("rollback leaked tentative state")
	}
	probe.revision++
	if cache.load(probe) {
		t.Fatal("cache survived a revision change")
	}
	source.revision = 1
	remember()
	probe.revision = 2
	if !cache.load(probe) {
		t.Fatal("delayed writer evicted a later revision")
	}
	for index := range statsLimit * 2 {
		source.id = fmt.Sprint(index)
		remember()
	}
	if len(cache.byID) > statsLimit {
		t.Fatal("unbounded cache")
	}
}

func TestMemberStatsOtherReceiverChangesWindowAndLevels(t *testing.T) {
	s, c := eventFixture(t)
	other := &Store{pool: s.pool, writers: make(chan struct{}, 2)}
	configureFixture(t, other, c, testkit.ValidRules)
	a, b := signalAlert("A"), signalAlert("B")
	saveSignals(t, s, c, a)
	b.Severity = "critical"
	b.StartsAt = a.StartsAt.Add(-time.Second)
	saveSignals(t, other, c, b)
	last := signalAlert("C")
	p := s.events[c.Scope].Policies[a.Name]
	last.StartsAt = b.StartsAt.Add(time.Duration(p.Window)*time.Second + 1)
	saveSignals(t, s, c, last)
	dbAssert(t, s, "total_count=2 AND active_count=2 AND severity='critical' FROM opspilot_control.events")
	dbAssert(t, s, "count(*)=2 AND count(event_id)=1 FROM opspilot_control.incident_jobs")
	saveSignals(t, s, c, recovery(b))
	dbAssert(t, s, "total_count=2 AND active_count=1 AND severity='medium' FROM opspilot_control.events")
}

// The first commit holds the local group long enough for two later requests
// to queue. Their notifications belong to different hotspot time buckets.
func TestGroupedSingletonCommitAndRollback(t *testing.T) {
	for _, fail := range []bool{false, true} {
		t.Run(fmt.Sprint(fail), func(t *testing.T) {
			s, c := eventFixture(t)
			policy := s.events[c.Scope].Policies["Backlog"]
			base := time.Now().UTC().Truncate(time.Second)
			first, release := make(chan struct{}), make(chan struct{})
			var once sync.Once
			unblock := func() { once.Do(func() { close(release) }) }
			defer unblock()
			observed := make(map[time.Time]intake.Counts)
			s.AfterCommit = func(_ routing.Scope, at time.Time, delta map[string]intake.Counts) {
				observed[at] = delta["Backlog"]
				if at.Equal(base) {
					close(first)
					<-release
				}
			}
			results := make(chan error, 3)
			submit := func(n int) {
				ctx := intake.WithReceivedAt(t.Context(), base.Add(time.Duration(n)*10*time.Second))
				results <- s.SaveAlerts(ctx, c.Scope, []intake.Alert{signalAlert(fmt.Sprint(n))})
			}
			go submit(0)
			select {
			case <-first:
			case <-time.After(5 * time.Second):
				t.Fatal("first commit timeout")
			}
			for n := 1; n <= 2; n++ {
				go submit(n)
				until := time.Now().Add(5 * time.Second)
				for {
					s.intakes.mu.Lock()
					queued := s.intakes.tail[policy]
					ok := queued != nil && !queued.started && len(queued.signals) == n
					s.intakes.mu.Unlock()
					if ok {
						break
					}
					if time.Now().After(until) {
						t.Fatal("request did not queue")
					}
					time.Sleep(time.Millisecond)
				}
			}
			if fail {
				_, err := s.pool.Exec(t.Context(), `ALTER TABLE opspilot_control.alerts ADD CONSTRAINT fail_last CHECK(fingerprint<>'2')`)
				if err != nil {
					t.Fatal(err)
				}
			}
			unblock()
			failures := 0
			for range 3 {
				if err := <-results; err != nil {
					failures++
				}
			}
			if fail {
				if failures != 2 || len(observed) != 1 {
					t.Fatal(failures, observed)
				}
				dbAssert(t, s, "count(*)=1 FROM opspilot_control.alerts")
				dbAssert(t, s, "count(*)=0 FROM opspilot_control.incident_jobs")
				if _, err := s.pool.Exec(t.Context(), "ALTER TABLE opspilot_control.alerts DROP CONSTRAINT fail_last"); err != nil {
					t.Fatal(err)
				}
				saveSignals(t, s, c, signalAlert("1"), signalAlert("2"))
			} else {
				if failures != 0 || len(observed) != 3 || observed[base.Add(10*time.Second)].NewJobs != 1 ||
					observed[base.Add(20*time.Second)].NewJobs != 0 {
					t.Fatal(failures, observed)
				}
			}
			dbAssert(t, s, "total_count=3 AND active_count=3 FROM opspilot_control.events")
			dbAssert(t, s, "count(*)=1 FROM opspilot_control.incident_jobs")
		})
	}
}

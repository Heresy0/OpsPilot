package dispatch

import (
	"context"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"opspilot/control/internal/routing"
	"opspilot/control/internal/testkit"
)

type idleStore struct {
	Store
	polls atomic.Int32
}

func (s *idleStore) Claim(context.Context, routing.Scope, time.Duration) (*Job, error) {
	s.polls.Add(1)
	return nil, nil
}

func TestIdlePollingAndLocalWake(t *testing.T) {
	for _, test := range []struct {
		name     string
		workers  int
		interval time.Duration
	}{
		{"dedicated", 0, time.Second},
		{"shared", 1, 250 * time.Millisecond},
	} {
		t.Run(test.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				ctx, cancel := context.WithCancel(t.Context())
				defer cancel()
				var workers sync.WaitGroup
				var store idleStore
				route := testkit.Route()
				wake := Start(ctx, &workers, []routing.Route{route}, Tuning{Workers: test.workers}, &store, nil)
				check := func(want int32) {
					t.Helper()
					synctest.Wait()
					if got := store.polls.Load(); got != want {
						t.Fatalf("got %d claims, want %d", got, want)
					}
				}
				check(1)
				time.Sleep(test.interval - time.Millisecond)
				check(1)
				time.Sleep(time.Millisecond)
				check(2)
				if (wake != nil) != (test.workers > 0) {
					t.Fatal("only the shared pool subscribes to commits")
				}
				if wake != nil {
					wake(route.Scope, 1)
					check(3)
				}
				cancel()
				workers.Wait()
			})
		})
	}
}

func TestTuningAndRoundRobin(t *testing.T) {
	for _, env := range []map[string]string{
		{"OPSPILOT_DISPATCH_WORKERS": "0"}, {"OPSPILOT_DISPATCH_WORKERS": "65"},
		{"OPSPILOT_DISPATCH_WORKERS": "2", "OPSPILOT_DISPATCH_PER_ROUTE": "3"},
		{"OPSPILOT_ALERT_BATCH_WRITE": "on?"}, {"OPSPILOT_DISPATCH_PER_ROUTE": "2"},
	} {
		if _, err := ParseTuning(func(k string) string { return env[k] }); err == nil {
			t.Fatal("accepted invalid tuning")
		}
	}
	hot, cold := testkit.Route(), testkit.Route()
	cold.Scope.Service = "cold"
	p := NewPool([]routing.Route{hot, cold}, Tuning{Workers: 4}, nil, nil)
	now := time.Now()
	r, g, _ := p.take(now)
	if r.scope != hot.Scope {
		t.Fatal("wrong first route")
	}
	other, gen, _ := p.take(now)
	if other.scope != cold.Scope {
		t.Fatal("missed cold route")
	}
	p.release(other, gen, false, time.Second, nil)
	p.Notify(cold.Scope, 1)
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

func (denied) Permit(context.Context, routing.Scope) (time.Duration, error) { return time.Second, nil }

func TestOnlyOnePermitProbePerRouteWhileDeliveriesOverlap(t *testing.T) {
	p := NewPool([]routing.Route{testkit.Route()}, Tuning{Workers: 3}, nil, denied{})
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

func TestDeniedNeverTakesLease(t *testing.T) {
	if job, delay, err := claimNext(t.Context(), nil, routing.Scope{}, denied{}); job != nil || delay <= 0 || err != nil {
		t.Fatal("denied permit is not work or a dispatch failure")
	}
}

func TestCommitWakeupsMatchAvailableWork(t *testing.T) {
	hot, cold := testkit.Route(), testkit.Route()
	cold.Scope.Service = "cold"
	p := NewPool([]routing.Route{hot, cold}, Tuning{Workers: 4, PerRoute: 3}, nil, nil)
	for _, test := range []struct {
		jobs       uint64
		busy, want int
	}{{1, 0, 1}, {20, 0, 3}, {20, 2, 1}, {1, 3, 0}} {
		p.routes[0].busy = test.busy
		p.Notify(hot.Scope, test.jobs)
		if got := len(p.wake); got != test.want {
			t.Fatalf("work=%d busy=%d got=%d", test.jobs, test.busy, got)
		}
		for range test.want {
			<-p.wake
		}
	}
	// A saturated hot service cannot consume the reserved cold slot.
	p.Notify(cold.Scope, 1)
	route, _, _ := p.take(time.Now())
	if route == nil || route.scope != cold.Scope || len(p.wake) != 1 {
		t.Fatal("cold wake lost")
	}
}

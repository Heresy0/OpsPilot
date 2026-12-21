package hotspot

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"opspilot/control/internal/dispatch"
	"opspilot/control/internal/intake"
	"opspilot/control/internal/metrics"
	"opspilot/control/internal/routing"
	"opspilot/control/internal/testkit"
)

type fakeHeat struct {
	reads, takes atomic.Int64
	block        chan struct{}
	started      chan struct{}
	err          error
	missing      bool
	empty        bool
	writes       []increment
	denied       time.Duration
}

func (f *fakeHeat) write(_ context.Context, group []increment) error {
	f.writes = append(f.writes, group...)
	return f.err
}
func (f *fakeHeat) heartbeat(context.Context, []string, int64, bool) error { return f.err }
func (f *fakeHeat) ping(context.Context) error                             { return f.err }
func (f *fakeHeat) read(ctx context.Context, _ string, rules []string, _ int64) (map[string]intake.Counts, bool, error) {
	if f.reads.Add(1) == 1 && f.started != nil {
		close(f.started)
	}
	if f.block != nil {
		select {
		case <-f.block:
		case <-ctx.Done():
			return nil, false, ctx.Err()
		}
	}
	return map[string]intake.Counts{rules[0]: {Firing: 600, Resolved: 2, NewJobs: 3}}, !f.missing, f.err
}
func (f *fakeHeat) take(context.Context, string, int, int) (time.Duration, error) {
	f.takes.Add(1)
	return f.denied, f.err
}
func (f *fakeHeat) Dispatchable(context.Context, routing.Scope) (bool, error) { return !f.empty, nil }
func (f *fakeHeat) Backlogs(context.Context) (map[[3]string]int64, error)     { return nil, nil }

func testHeat(t *testing.T, f *fakeHeat, mode string) (*Tracker, routing.Route) {
	t.Helper()
	c := testkit.Route()
	c.Tenant, c.Owner, c.AlertReadToken = "test-tenant", "alice", "read-alerts"
	cfg, err := ParseConfig(func(k string) string {
		return map[string]string{"OPSPILOT_HOTSPOT_MODE": mode, "OPSPILOT_REDIS_NAMESPACE": "qa",
			"OPSPILOT_REDIS_URL": "redis://127.0.0.1:6379/15"}[k]
	}, []routing.Route{c})
	if err != nil {
		t.Fatal(err)
	}
	return newHotspots(cfg, []routing.Route{c}, f, f, f, time.Now().Add(-90*time.Second)), c
}

func TestHotspotConfiguration(t *testing.T) {
	if cfg, err := ParseConfig(func(string) string { return "" }, nil); err != nil || cfg.mode != "off" || cfg.options != nil {
		t.Fatal("Redis must be opt-in")
	}
	for _, url := range []string{"", "redis://", "unix:///tmp/socket", "redis://example.invalid?max_retries=5", "invalid:private"} {
		_, err := ParseConfig(func(k string) string {
			return map[string]string{"OPSPILOT_HOTSPOT_MODE": "enforce", "OPSPILOT_REDIS_NAMESPACE": "qa", "OPSPILOT_REDIS_URL": url}[k]
		}, nil)
		if err == nil || err.Error() != "invalid OPSPILOT_REDIS_URL" {
			t.Fatalf("unsafe URL accepted or exposed: %v", err)
		}
	}
	for _, bad := range [][]any{{"5", nil, "0"}, {"5", "2", "6"}, {"-1", "0", "0"}, {1, "0", "0"}} {
		if _, err := parseCounts(bad); err == nil {
			t.Fatal("accepted invalid hash")
		}
	}
}

func TestPressureOnlyTightensOnGrowingBacklogAndReleasesInSteps(t *testing.T) {
	var p pressure
	at := int64(1000)
	check := func(f, d int64, want string, limited bool) {
		t.Helper()
		at += 5
		p.sample(at, f, d, true)
		if p.level != want || p.tight != limited {
			t.Fatalf("sample=%d/%d got %+v want %s/%t", f, d, p, want, limited)
		}
	}
	check(99, 0, "NORMAL", false)
	check(100, 0, "WARNING", false)
	check(500, 0, "STORM", false)
	check(10000, 0, "STORM", false)
	check(700, 1, "STORM", false)
	p.sample(at, 700, 2, true)
	if p.tight {
		t.Fatal("repeated sample must not count twice")
	}
	check(700, 2, "STORM", true)
	check(400, 2, "STORM", true)
	for range 2 {
		check(399, 2, "STORM", true)
	}
	check(399, 2, "WARNING", false)
	check(80, 1, "WARNING", false)
	for range 2 {
		check(79, 0, "WARNING", false)
	}
	check(79, 0, "NORMAL", false)
	p.sample(at+5, 0, 0, false)
	if p.level != "UNKNOWN" || p.tight {
		t.Fatal("missing bucket appeared healthy")
	}
}

func TestCapacityLossInvalidatesCachedQualityAndEmptyQueuesSpendNothing(t *testing.T) {
	f := &fakeHeat{empty: true}
	h, c := testHeat(t, f, "enforce")
	now := time.Now()
	h.sample(t.Context(), windowEnd(now))
	if pause, err := h.Permit(t.Context(), c.Scope); !errors.Is(err, dispatch.ErrNoWork) || pause != 0 || f.takes.Load() != 0 {
		t.Fatal("empty route spent a permit")
	}
	before := metrics.Dropped.Load()
	for i := 0; i <= bufferLimit; i++ {
		at := now.Add(-time.Duration(i*bucketSeconds) * time.Second)
		h.Record(c.Scope, at, map[string]intake.Counts{c.AlertName: {Firing: 1}})
	}
	if len(h.pending) != bufferLimit || metrics.Dropped.Load() != before+1 {
		t.Fatal("counter buffer not bounded")
	}
	if got := h.Describe(t.Context(), c.Scope); got.State != "UNKNOWN" || got.Quota != "local" || got.Quality != "warming" {
		t.Fatalf("incomplete data looked healthy: %+v", got)
	}
	if f.reads.Load() != 2 {
		t.Fatal("cached window reused after a loss")
	}
	h.Flush(t.Context(), time.Now())
	if len(f.writes) != bufferLimit || len(h.pending) != 0 {
		t.Fatal("undamaged data was not drained")
	}
}

func TestFailedReadNotCachedAndMissingHeartbeatNotZero(t *testing.T) {
	f := &fakeHeat{err: errors.New("disconnected")}
	h, c := testHeat(t, f, "enforce")
	r := h.routes[c.Scope]
	end := windowEnd(time.Now())
	if _, err := h.loadWindow(t.Context(), r, end); err == nil || r.cached != nil {
		t.Fatal("failed read was cached")
	}
	f.err, f.missing = nil, true
	h.probe(t.Context(), time.Now().Add(time.Second))
	w, err := h.loadWindow(t.Context(), r, end+2*windowSeconds)
	if err != nil || w.quality != "incomplete" || f.reads.Load() != 2 {
		t.Fatalf("invalid sampling quality: %s, %v", w.quality, err)
	}
}

func TestCommitAggregationAndUnknownWriteNeverReplayed(t *testing.T) {
	f := &fakeHeat{}
	h, c := testHeat(t, f, "enforce")
	now := time.Unix(125, 0)
	for range 1000 {
		h.Record(c.Scope, now, map[string]intake.Counts{c.AlertName: {Firing: 1}})
	}
	h.Record(c.Scope, now.Add(-time.Nanosecond), map[string]intake.Counts{c.AlertName: {Resolved: 1}})
	if len(h.pending) != 2 || len(f.writes) != 0 {
		t.Fatal("incorrect bucket or synchronous commit I/O")
	}
	before := metrics.Dropped.Load()
	f.err = errors.New("result unknown")
	h.Flush(t.Context(), time.Now())
	h.Flush(t.Context(), time.Now())
	if metrics.Dropped.Load()-before != 1001 || len(f.writes) != 2 || h.Health() != "degraded" {
		t.Fatal("replayed ambiguous increments")
	}
	for range 2 {
		h.failed(time.Now())
	}
	f.err = nil
	h.probe(t.Context(), time.Now())
	if h.available() {
		t.Fatal("probe ignored circuit cooldown")
	}
	h.probe(t.Context(), time.Now().Add(3*time.Second))
	if h.Health() != "warming" {
		t.Fatal("recovered without a full window")
	}
}

func TestWindowSingleflightCancellationAndAuthority(t *testing.T) {
	f := &fakeHeat{block: make(chan struct{}), started: make(chan struct{})}
	h, c := testHeat(t, f, "observe")
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	r, end := h.routes[c.Scope], windowEnd(time.Now())
	left := make(chan error, 1)
	go func() { _, err := h.loadWindow(ctx, r, end); left <- err }()
	<-f.started
	cancel()
	if !errors.Is(<-left, context.Canceled) {
		t.Fatal("caller did not cancel")
	}
	var wg sync.WaitGroup
	for range 1000 {
		wg.Go(func() {
			w, err := h.loadWindow(t.Context(), r, end)
			if err != nil || w.total.Firing != 600 || w.quality != "complete" {
				t.Errorf("shared result: %v, %v", w, err)
			}
		})
	}
	close(f.block)
	wg.Wait()
	if f.reads.Load() != 1 {
		t.Fatalf("expected one shared read, got %d", f.reads.Load())
	}
	r.mu.Lock()
	r.cached.at = time.Now().Add(-2 * time.Second)
	r.mu.Unlock()
	if _, err := h.loadWindow(t.Context(), r, end); err != nil || f.reads.Load() != 2 {
		t.Fatal("cache did not expire")
	}
	for _, field := range []string{"tenant", "owner", "source", "version", "service", "rules", "environment"} {
		x := c
		switch field {
		case "tenant":
			x.Tenant = "another"
		case "owner":
			x.Owner = "another"
		case "source":
			x.Scope.Source = "another"
		case "version":
			x.Scope.Version = "another"
		case "service":
			x.Scope.Service = "another"
		case "environment":
			x.Scope.Environment = "staging"
		case "rules":
			x.AlertName = "Another"
		}
		other := newHotspots(h.cfg, []routing.Route{x}, f, f, f, time.Now()).routes[x.Scope]
		if r.prefix == other.prefix {
			t.Fatalf("shared %s cache", field)
		}
		if (field == "source" || field == "rules" || field == "version") && r.bucket != other.bucket {
			t.Fatal("rate scope bypass")
		}
	}
}

func TestModesAndDegradedLocalRate(t *testing.T) {
	for _, mode := range []string{"observe", "enforce"} {
		f := &fakeHeat{denied: time.Second}
		h, c := testHeat(t, f, mode)
		h.sample(t.Context(), windowEnd(time.Now()))
		if s := h.Describe(t.Context(), c.Scope); s.Quality == "complete" && (s.State != "STORM" || s.Quota != "normal") {
			t.Fatalf("wrong pressure %+v", s)
		}
		delay, err := h.Permit(t.Context(), c.Scope)
		if err != nil || (delay > 0) != (mode == "enforce") || f.takes.Load() != 1 {
			t.Fatal("wrong permit behavior")
		}
		h.failed(time.Now())
		r := h.routes[c.Scope]
		now := time.Now()
		if h.local(r, now) != 0 || h.local(r, now) <= 0 {
			t.Fatal("unbounded local rate")
		}
		if s := h.Describe(t.Context(), c.Scope); s.Quality != "degraded" || s.State != "UNKNOWN" || s.Quota != "local" {
			t.Fatal("served stale snapshot")
		}
	}
}

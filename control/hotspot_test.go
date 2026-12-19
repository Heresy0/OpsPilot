package main

import (
	"context"
	"errors"
	"net/http"
	"sync"
	"sync/atomic"
	"testing"
	"time"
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
func (f *fakeHeat) read(ctx context.Context, _ string, rules []string, _ int64) (map[string]counts, bool, error) {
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
	return map[string]counts{rules[0]: {Firing: 600, Resolved: 2, NewJobs: 3}}, !f.missing, f.err
}
func (f *fakeHeat) take(context.Context, string, int, int) (time.Duration, error) {
	f.takes.Add(1)
	return f.denied, f.err
}
func (f *fakeHeat) dispatchable(context.Context, Scope) (bool, error)     { return !f.empty, nil }
func (f *fakeHeat) backlogs(context.Context) (map[[3]string]int64, error) { return nil, nil }

func testHeat(t *testing.T, f *fakeHeat, mode string) (*hotspots, config) {
	t.Helper()
	c := testConfig()
	c.tenant, c.owner, c.alertReadToken = "test-tenant", "alice", "read-alerts"
	cfg, err := parseHotspots(func(k string) string {
		return map[string]string{"OPSPILOT_HOTSPOT_MODE": mode, "OPSPILOT_REDIS_NAMESPACE": "qa",
			"OPSPILOT_REDIS_URL": "redis://127.0.0.1:6379/15"}[k]
	}, []config{c})
	if err != nil {
		t.Fatal(err)
	}
	return newHotspots(cfg, []config{c}, f, f, f, time.Now().Add(-90*time.Second)), c
}

func TestHotspotConfiguration(t *testing.T) {
	if cfg, err := parseHotspots(func(string) string { return "" }, nil); err != nil || cfg.mode != "off" || cfg.options != nil {
		t.Fatal("Redis must be opt-in")
	}
	for _, url := range []string{"", "redis://", "unix:///tmp/socket", "redis://example.invalid?max_retries=5", "invalid:private"} {
		_, err := parseHotspots(func(k string) string {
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
	if pause, err := h.permit(t.Context(), c.scope); !errors.Is(err, errNoWork) || pause != 0 || f.takes.Load() != 0 {
		t.Fatal("empty route spent a permit")
	}
	before := dropped.Load()
	for i := 0; i <= bufferLimit; i++ {
		at := now.Add(-time.Duration(i*bucketSeconds) * time.Second)
		h.record(c.scope, at, map[string]counts{c.alertName: {Firing: 1}})
	}
	if len(h.pending) != bufferLimit || dropped.Load() != before+1 {
		t.Fatal("counter buffer not bounded")
	}
	if got := h.describe(t.Context(), c.scope); got.State != "UNKNOWN" || got.Quota != "local" || got.Quality != "warming" {
		t.Fatalf("incomplete data looked healthy: %+v", got)
	}
	if f.reads.Load() != 2 {
		t.Fatal("cached window reused after a loss")
	}
	h.flush(t.Context(), time.Now())
	if len(f.writes) != bufferLimit || len(h.pending) != 0 {
		t.Fatal("undamaged data was not drained")
	}
}

func TestFailedReadNotCachedAndMissingHeartbeatNotZero(t *testing.T) {
	f := &fakeHeat{err: errors.New("disconnected")}
	h, c := testHeat(t, f, "enforce")
	r := h.routes[c.scope]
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
		h.record(c.scope, now, map[string]counts{c.alertName: {Firing: 1}})
	}
	h.record(c.scope, now.Add(-time.Nanosecond), map[string]counts{c.alertName: {Resolved: 1}})
	if len(h.pending) != 2 || len(f.writes) != 0 {
		t.Fatal("incorrect bucket or synchronous commit I/O")
	}
	before := dropped.Load()
	f.err = errors.New("result unknown")
	h.flush(t.Context(), time.Now())
	h.flush(t.Context(), time.Now())
	if dropped.Load()-before != 1001 || len(f.writes) != 2 || h.health() != "degraded" {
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
	if h.health() != "warming" {
		t.Fatal("recovered without a full window")
	}
}

func TestWindowSingleflightCancellationAndAuthority(t *testing.T) {
	f := &fakeHeat{block: make(chan struct{}), started: make(chan struct{})}
	h, c := testHeat(t, f, "observe")
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	r, end := h.routes[c.scope], windowEnd(time.Now())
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
			x.tenant = "another"
		case "owner":
			x.owner = "another"
		case "source":
			x.scope.Source = "another"
		case "version":
			x.scope.Version = "another"
		case "service":
			x.scope.Service = "another"
		case "environment":
			x.scope.Environment = "staging"
		case "rules":
			x.alertName = "Another"
		}
		other := newHotspots(h.cfg, []config{x}, f, f, f, time.Now()).routes[x.scope]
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
		if s := h.describe(t.Context(), c.scope); s.Quality == "complete" && (s.State != "STORM" || s.Quota != "normal") {
			t.Fatalf("wrong pressure %+v", s)
		}
		delay, err := h.permit(t.Context(), c.scope)
		if err != nil || (delay > 0) != (mode == "enforce") || f.takes.Load() != 1 {
			t.Fatal("wrong permit behavior")
		}
		h.failed(time.Now())
		r := h.routes[c.scope]
		now := time.Now()
		if h.local(r, now) != 0 || h.local(r, now) <= 0 {
			t.Fatal("unbounded local rate")
		}
		if s := h.describe(t.Context(), c.scope); s.Quality != "degraded" || s.State != "UNKNOWN" || s.Quota != "local" {
			t.Fatal("served stale snapshot")
		}
	}
}

func TestHotspotAndRuleAuthorization(t *testing.T) {
	f := &fakeHeat{}
	h, c := testHeat(t, f, "observe")
	path := "/internal/v1/alert-hotspots?source=tokyo-test&service=sopilot-tokyo&environment=production"
	handler := api(c, &PostgresStore{heat: h})
	for _, tc := range []struct {
		token, path string
		status      int
	}{
		{c.alertToken, path, 401}, {c.alertReadToken, path + "&owner=other", 422},
		{c.alertReadToken, path + "&source=foo", 422},
		{c.alertReadToken, "/internal/v1/alert-hotspots?source=other&service=sopilot-tokyo&environment=production", 403},
	} {
		if got := perform(handler, http.MethodGet, tc.path, tc.token, ""); got.Code != tc.status {
			t.Errorf("status = %d", got.Code)
		}
	}
	if f.reads.Load() != 0 {
		t.Fatal("unauthorized read reached cache")
	}
	if got := perform(handler, http.MethodGet, path, c.alertReadToken, ""); got.Code != 200 || got.Header().Get("Cache-Control") != "no-store" {
		t.Fatal("missing private result")
	}
	stub := &intakeStub{}
	c.additionalAlertNames = map[string]struct{}{"Backup": {}}
	handler = api(c, stub)
	filter := "/internal/v1/alerts?source=tokyo-test&service=sopilot-tokyo&environment=production&rule="
	if got := perform(handler, "GET", filter+"Other", c.alertReadToken, ""); got.Code != 403 {
		t.Fatal("unknown rule")
	}
	if got := perform(handler, "GET", filter+"Backup", c.alertReadToken, ""); got.Code != 200 || stub.alertFilter.Rule != "Backup" {
		t.Fatal("lost filter")
	}
}

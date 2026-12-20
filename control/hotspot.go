package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"sync"
	"sync/atomic"
	"time"

	"golang.org/x/sync/singleflight"
)

const bufferLimit = 4096

var (
	dropped, hotspotQueries, hotspotReads, hotspotErrors, limited, wouldLimit, permits, localPermits atomic.Uint64
	errNoWork                                                                                        = errors.New("no dispatchable jobs")
)

func (c counts) plus(d counts) counts {
	return counts{Firing: c.Firing + d.Firing, Resolved: c.Resolved + d.Resolved, NewJobs: c.NewJobs + d.NewJobs,
		NewInstances: c.NewInstances + d.NewInstances, NewMembers: c.NewMembers + d.NewMembers, NewEvents: c.NewEvents + d.NewEvents}
}

type counterKey struct {
	prefix, rule string
	bucket       int64
}
type increment struct {
	counterKey
	counts
}

type pressure struct {
	level         string
	end, depth    int64
	below, growth int
	tight         bool
}

func (p *pressure) sample(end, firing, depth int64, complete bool) {
	if !complete {
		*p = pressure{level: "UNKNOWN", depth: depth}
		return
	}
	if end <= p.end {
		return
	}
	if p.end+bucketSeconds != end {
		*p = pressure{level: "NORMAL", depth: depth}
	}
	if depth > p.depth {
		p.growth++
	} else {
		p.growth = 0
	}
	p.depth, p.end = depth, end
	switch {
	case firing >= 500:
		p.level, p.below = "STORM", 0
	case p.level == "STORM" && firing < 400, p.level == "WARNING" && firing < 80:
		p.below++
		if p.below >= 3 {
			if p.level == "STORM" {
				p.level = "WARNING"
			} else {
				p.level = "NORMAL"
			}
			p.below = 0
		}
	case p.level == "NORMAL" && firing >= 100:
		p.level, p.below = "WARNING", 0
	default:
		p.below = 0
	}
	p.tight = p.level == "STORM" && depth > 0 && (p.tight || p.growth >= 2)
}

type routeHeat struct {
	prefix, bucket string
	rules          []string
	mu             sync.Mutex
	pressure       pressure
	nextLocal      time.Time
	cached         *window
}

type dispatchMonitor interface {
	backlogs(context.Context) (map[[3]string]int64, error)
	dispatchable(context.Context, Scope) (bool, error)
}

type hotspots struct {
	cfg      hotspotConfig
	stats    counterBackend
	rates    rateBackend
	db       dispatchMonitor
	routes   map[Scope]*routeHeat
	prefixes []string
	group    singleflight.Group

	mu         sync.Mutex
	pending    map[counterKey]counts
	cleanSince int64
	epoch      uint64
	failures   int
	offline    bool
	nextProbe  time.Time
	tainted    bool
}

func floorBucket(t time.Time) int64 { return t.Unix() / bucketSeconds * bucketSeconds }
func windowEnd(t time.Time) int64   { return floorBucket(t.Add(-500 * time.Millisecond)) }

func newHotspots(cfg hotspotConfig, routes []config, stats counterBackend, rates rateBackend, db dispatchMonitor, now time.Time) *hotspots {
	h := &hotspots{cfg: cfg, stats: stats, rates: rates, db: db, routes: make(map[Scope]*routeHeat),
		pending: make(map[counterKey]counts), cleanSince: floorBucket(now) + bucketSeconds}
	for _, c := range routes {
		r := &routeHeat{rules: []string{c.alertName}, pressure: pressure{level: "UNKNOWN"}}
		for name := range c.additionalAlertNames {
			if name != c.alertName {
				r.rules = append(r.rules, name)
			}
		}
		slices.Sort(r.rules)
		key, _ := json.Marshal([]any{cfg.namespace, c.tenant, c.owner, c.scope, r.rules})
		r.prefix = fmt.Sprintf("ops:v11:stats:%x", sha256.Sum256(key))
		r.bucket = fmt.Sprintf("ops:v11:dispatch:%s:%s:%s:%s", cfg.namespace, c.tenant, c.scope.Environment, c.scope.Service)
		if cfg.mode == "observe" {
			r.bucket += ":observe"
		}
		h.prefixes = append(h.prefixes, r.prefix)
		h.routes[c.scope] = r
	}
	return h
}

// Called after commit. No network I/O or per-event goroutines on the request path.
func (h *hotspots) record(scope Scope, at time.Time, delta map[string]counts) {
	r := h.routes[scope]
	h.mu.Lock()
	defer h.mu.Unlock()
	for name, c := range delta {
		if r != nil && slices.Contains(r.rules, name) {
			k := counterKey{r.prefix, name, floorBucket(at)}
			old, exists := h.pending[k]
			if exists || len(h.pending) < bufferLimit {
				h.pending[k] = old.plus(c)
				continue
			}
		}
		dropped.Add(uint64(c.Firing + c.Resolved))
		h.incomplete(time.Now())
	}
}

func (h *hotspots) incomplete(now time.Time) {
	h.tainted = true
	h.epoch++
	h.cleanSince = max(h.cleanSince, floorBucket(now)+bucketSeconds)
}

func (h *hotspots) failed(now time.Time) {
	hotspotErrors.Add(1)
	h.mu.Lock()
	defer h.mu.Unlock()
	h.incomplete(now)
	h.offline = true
	h.failures++
	delay := 250 * time.Millisecond
	if h.failures >= 3 {
		delay = 2 * time.Second
	}
	h.nextProbe = now.Add(delay)
}

func (h *hotspots) available() bool {
	h.mu.Lock()
	defer h.mu.Unlock()
	return !h.offline
}

func (h *hotspots) probe(ctx context.Context, now time.Time) {
	h.mu.Lock()
	due := !now.Before(h.nextProbe)
	h.mu.Unlock()
	if !due {
		return
	}
	probe, cancel := context.WithTimeout(ctx, 250*time.Millisecond)
	defer cancel()
	if h.stats.ping(probe) != nil {
		h.failed(now)
		return
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.offline {
		h.incomplete(now)
	}
	h.offline, h.failures, h.nextProbe = false, 0, now.Add(time.Second)
}

func (h *hotspots) flush(ctx context.Context, now time.Time) {
	h.mu.Lock()
	if len(h.pending) == 0 {
		h.mu.Unlock()
		return
	}
	buff := h.pending
	h.pending = make(map[counterKey]counts)
	online := !h.offline
	h.mu.Unlock()
	group := make([]increment, 0, len(buff))
	var size uint64
	for key, c := range buff {
		group = append(group, increment{key, c})
		size += uint64(c.Firing + c.Resolved)
	}
	if online {
		write, cancel := context.WithTimeout(ctx, 350*time.Millisecond)
		defer cancel()
		if h.stats.write(write, group) == nil {
			return
		}
		h.failed(now)
	}
	// Do not guess how much of an interrupted pipeline was applied.
	dropped.Add(size)
}

func (h *hotspots) run(ctx context.Context) {
	tick := time.NewTicker(100 * time.Millisecond)
	defer tick.Stop()
	// A slow backlog query must not delay the next 100 ms counter exchange.
	samples := make(chan int64, 1)
	var sampler sync.WaitGroup
	sampler.Go(func() {
		for {
			select {
			case <-ctx.Done():
				return
			case end := <-samples:
				h.sample(ctx, end)
			}
		}
	})
	defer sampler.Wait()
	last := windowEnd(time.Now())
	for {
		select {
		case <-ctx.Done():
			return
		case <-tick.C:
			now := time.Now()
			h.probe(ctx, now)
			h.flush(ctx, now)
			end := windowEnd(now)
			if end <= last {
				continue
			}
			last = end
			h.mu.Lock()
			valid := !h.tainted && end-bucketSeconds >= h.cleanSince
			h.tainted = false
			h.mu.Unlock()
			if h.available() {
				beat, cancel := context.WithTimeout(ctx, 250*time.Millisecond)
				err := h.stats.heartbeat(beat, h.prefixes, end-bucketSeconds, valid)
				cancel()
				if err != nil {
					h.failed(now)
				}
			}
			select {
			case samples <- end:
			case <-ctx.Done():
				return
			}
		}
	}
}

func (h *hotspots) sample(ctx context.Context, end int64) {
	sample, cancel := context.WithTimeout(ctx, 900*time.Millisecond)
	defer cancel()
	backlogs, dbErr := h.db.backlogs(sample)
	var wg sync.WaitGroup
	slots := make(chan struct{}, 4)
	for scope, r := range h.routes {
		wg.Go(func() {
			select {
			case slots <- struct{}{}:
				defer func() { <-slots }()
			case <-sample.Done():
				return
			}
			w, err := h.loadWindow(sample, r, end)
			depth := backlogs[[3]string{scope.Source, scope.Service, scope.Environment}]
			r.mu.Lock()
			defer r.mu.Unlock()
			r.pressure.sample(end, w.total.Firing, depth, err == nil && dbErr == nil && w.quality == "complete")
		})
	}
	wg.Wait()
}

func (h *hotspots) current(r *routeHeat, now time.Time) pressure {
	r.mu.Lock()
	p := r.pressure
	r.mu.Unlock()
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.offline || p.end-windowSeconds < h.cleanSince || p.end < windowEnd(now)-bucketSeconds {
		p.level, p.tight = "UNKNOWN", false
	}
	return p
}

func (h *hotspots) local(r *routeHeat, now time.Time) time.Duration {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.nextLocal.After(now) {
		return r.nextLocal.Sub(now)
	}
	r.nextLocal = now.Add(time.Second / time.Duration(h.cfg.fallback))
	localPermits.Add(1)
	return 0
}

func (h *hotspots) permit(ctx context.Context, scope Scope) (time.Duration, error) {
	r := h.routes[scope]
	if r == nil {
		return 0, errors.New("unregistered dispatch route")
	}
	check, cancel := context.WithTimeout(ctx, time.Second)
	ready, err := h.db.dispatchable(check, scope)
	cancel()
	if err != nil {
		storageErrors.Add(1)
		return 0, err
	}
	if !ready {
		return 0, errNoWork
	}
	now := time.Now()
	p := h.current(r, now)
	var delay time.Duration
	if p.level != "UNKNOWN" {
		rate := h.cfg.rate
		if p.tight {
			rate = h.cfg.storm
		}
		req, cancel := context.WithTimeout(ctx, 250*time.Millisecond)
		delay, err = h.rates.take(req, r.bucket, rate, min(h.cfg.burst, rate))
		cancel()
		if err != nil {
			h.failed(time.Now())
		}
	}
	if p.level == "UNKNOWN" || err != nil {
		delay = h.local(r, time.Now())
	}
	if h.cfg.mode == "observe" {
		if delay > 0 {
			wouldLimit.Add(1)
		}
		return 0, nil
	}
	if delay > 0 {
		limited.Add(1)
	} else {
		permits.Add(1)
	}
	return delay, nil
}

func (s *PostgresStore) dispatchable(ctx context.Context, scope Scope) (bool, error) {
	var ready bool
	// Match claimJobSQL's two partial indexes. A join can rescan all alerts
	// in a small route for every unrelated job before the first ANALYZE.
	// Check by primary key, without locking a job while acquiring the permit.
	err := s.pool.QueryRow(ctx, `SELECT EXISTS (
		SELECT 1 FROM opspilot_control.alerts WHERE source=$1 AND service=$2 AND environment=$3
	) AND (EXISTS (
		SELECT 1 FROM opspilot_control.incident_jobs j
		WHERE j.state='pending' AND j.available_at<=statement_timestamp()
		  AND (SELECT (source,service,environment)=($1,$2,$3) FROM opspilot_control.alerts WHERE id=j.alert_id)
	) OR EXISTS (
		SELECT 1 FROM opspilot_control.incident_jobs j
		WHERE j.state='running' AND j.lease_expires_at<=statement_timestamp()
		  AND (SELECT (source,service,environment)=($1,$2,$3) FROM opspilot_control.alerts WHERE id=j.alert_id)
	))`,
		scope.Source, scope.Service, scope.Environment).Scan(&ready)
	return ready, err
}

func (s *PostgresStore) backlogs(ctx context.Context) (map[[3]string]int64, error) {
	rows, err := s.pool.Query(ctx, `SELECT a.source,a.service,a.environment,count(*)
		FROM opspilot_control.incident_jobs j JOIN opspilot_control.alerts a ON j.alert_id=a.id
		WHERE j.state IN ('pending','running') GROUP BY 1,2,3`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := map[[3]string]int64{}
	for rows.Next() {
		var k [3]string
		var n int64
		if err := rows.Scan(&k[0], &k[1], &k[2], &n); err != nil {
			return nil, err
		}
		out[k] = n
	}
	return out, rows.Err()
}

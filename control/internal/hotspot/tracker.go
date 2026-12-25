// Package hotspot 汇总已提交的告警，按路由统计热点并控制派发速率。
package hotspot

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"sync"
	"time"

	"github.com/redis/go-redis/v9"
	"golang.org/x/sync/singleflight"

	"opspilot/control/internal/dispatch"
	"opspilot/control/internal/intake"
	"opspilot/control/internal/metrics"
	"opspilot/control/internal/routing"
)

const (
	bufferLimit          = 4096
	flushInterval        = 100 * time.Millisecond
	windowLag            = 500 * time.Millisecond
	redisOpTimeout       = 250 * time.Millisecond
	flushTimeout         = 350 * time.Millisecond
	sampleTimeout        = 900 * time.Millisecond
	maxConcurrentSamples = 4
)

// 升级看最近一分钟的触发数。降级要求连续多个采样点低于更低的阈值，避免状态来回切换。
const (
	warningThreshold         = 100
	warningRecoveryThreshold = 80
	stormThreshold           = 500
	stormRecoveryThreshold   = 400
	recoverySamples          = 3
	backlogGrowthSamples     = 2
)

type counterKey struct {
	prefix, rule string
	bucket       int64
}

type increment struct {
	counterKey
	intake.Counts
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
	case firing >= stormThreshold:
		p.level, p.below = "STORM", 0
	case p.level == "STORM" && firing < stormRecoveryThreshold,
		p.level == "WARNING" && firing < warningRecoveryThreshold:
		p.below++
		if p.below >= recoverySamples {
			if p.level == "STORM" {
				p.level = "WARNING"
			} else {
				p.level = "NORMAL"
			}
			p.below = 0
		}
	case p.level == "NORMAL" && firing >= warningThreshold:
		p.level, p.below = "WARNING", 0
	default:
		p.below = 0
	}
	// 风暴期间积压连续增长才收紧配额，积压清空或退出风暴时解除。
	p.tight = p.level == "STORM" && depth > 0 && (p.tight || p.growth >= backlogGrowthSamples)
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
	Backlogs(context.Context) (map[[3]string]int64, error)
	Dispatchable(context.Context, routing.Scope) (bool, error)
}

type Tracker struct {
	client   *redis.Client
	cfg      Config
	stats    counterBackend
	rates    rateBackend
	db       dispatchMonitor
	routes   map[routing.Scope]*routeHeat
	prefixes []string
	group    singleflight.Group

	mu         sync.Mutex
	pending    map[counterKey]intake.Counts
	cleanSince int64
	epoch      uint64
	failures   int
	offline    bool
	nextProbe  time.Time
	tainted    bool
}

func floorBucket(t time.Time) int64 { return t.Unix() / bucketSeconds * bucketSeconds }
func windowEnd(t time.Time) int64   { return floorBucket(t.Add(-windowLag)) }

func newHotspots(cfg Config, routes []routing.Route, stats counterBackend, rates rateBackend, db dispatchMonitor, now time.Time) *Tracker {
	h := &Tracker{
		cfg:        cfg,
		stats:      stats,
		rates:      rates,
		db:         db,
		routes:     make(map[routing.Scope]*routeHeat),
		pending:    make(map[counterKey]intake.Counts),
		cleanSince: floorBucket(now) + bucketSeconds,
	}
	for _, c := range routes {
		r := &routeHeat{rules: []string{c.AlertName}, pressure: pressure{level: "UNKNOWN"}}
		for name := range c.AdditionalAlertNames {
			if name != c.AlertName {
				r.rules = append(r.rules, name)
			}
		}
		slices.Sort(r.rules)
		key, _ := json.Marshal([]any{cfg.namespace, c.Tenant, c.Owner, c.Scope, r.rules})
		r.prefix = fmt.Sprintf("ops:v11:stats:%x", sha256.Sum256(key))
		r.bucket = fmt.Sprintf("ops:v11:dispatch:%s:%s:%s:%s", cfg.namespace, c.Tenant, c.Scope.Environment, c.Scope.Service)
		if cfg.mode == "observe" {
			r.bucket += ":observe"
		}
		h.prefixes = append(h.prefixes, r.prefix)
		h.routes[c.Scope] = r
	}
	return h
}

// Record 在事务提交后只合并内存计数，Redis 写入由后台批量完成。
func (h *Tracker) Record(scope routing.Scope, at time.Time, delta map[string]intake.Counts) {
	r := h.routes[scope]
	h.mu.Lock()
	defer h.mu.Unlock()
	for name, c := range delta {
		if r != nil && slices.Contains(r.rules, name) {
			k := counterKey{prefix: r.prefix, rule: name, bucket: floorBucket(at)}
			old, exists := h.pending[k]
			if exists || len(h.pending) < bufferLimit {
				h.pending[k] = old.Plus(c)
				continue
			}
		}
		metrics.Dropped.Add(uint64(c.Firing + c.Resolved))
		h.incomplete(time.Now())
	}
}

func (h *Tracker) incomplete(now time.Time) {
	h.tainted = true
	h.epoch++
	h.cleanSince = max(h.cleanSince, floorBucket(now)+bucketSeconds)
}

func (h *Tracker) failed(now time.Time) {
	metrics.HotspotErrors.Add(1)
	h.mu.Lock()
	defer h.mu.Unlock()
	h.incomplete(now)
	h.offline = true
	h.failures++
	const slowProbeAfter = 3
	delay := 250 * time.Millisecond
	if h.failures >= slowProbeAfter {
		delay = 2 * time.Second
	}
	h.nextProbe = now.Add(delay)
}

func (h *Tracker) available() bool {
	h.mu.Lock()
	defer h.mu.Unlock()
	return !h.offline
}

func (h *Tracker) probe(ctx context.Context, now time.Time) {
	h.mu.Lock()
	due := !now.Before(h.nextProbe)
	h.mu.Unlock()
	if !due {
		return
	}
	probe, cancel := context.WithTimeout(ctx, redisOpTimeout)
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

func (h *Tracker) Flush(ctx context.Context, now time.Time) {
	h.mu.Lock()
	if len(h.pending) == 0 {
		h.mu.Unlock()
		return
	}
	buff := h.pending
	h.pending = make(map[counterKey]intake.Counts)
	online := !h.offline
	h.mu.Unlock()
	group := make([]increment, 0, len(buff))
	var size uint64
	for key, c := range buff {
		group = append(group, increment{key, c})
		size += uint64(c.Firing + c.Resolved)
	}
	if online {
		write, cancel := context.WithTimeout(ctx, flushTimeout)
		defer cancel()
		if h.stats.write(write, group) == nil {
			return
		}
		h.failed(now)
	}
	// 中断后无法判断流水线已写入多少计数，整批标记为丢弃，避免重复累加。
	metrics.Dropped.Add(size)
}

func (h *Tracker) Run(ctx context.Context) {
	tick := time.NewTicker(flushInterval)
	defer tick.Stop()
	// 积压查询与计数刷新分开执行，慢查询不会直接阻塞当前批次写入。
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
			h.Flush(ctx, now)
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
				beat, cancel := context.WithTimeout(ctx, redisOpTimeout)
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

func (h *Tracker) sample(ctx context.Context, end int64) {
	sample, cancel := context.WithTimeout(ctx, sampleTimeout)
	defer cancel()
	backlogs, dbErr := h.db.Backlogs(sample)
	var wg sync.WaitGroup
	slots := make(chan struct{}, maxConcurrentSamples)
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
			complete := err == nil && dbErr == nil && w.quality == "complete"
			r.pressure.sample(end, w.total.Firing, depth, complete)
		})
	}
	wg.Wait()
}

func (h *Tracker) current(r *routeHeat, now time.Time) pressure {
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

func (h *Tracker) local(r *routeHeat, now time.Time) time.Duration {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.nextLocal.After(now) {
		return r.nextLocal.Sub(now)
	}
	r.nextLocal = now.Add(time.Second / time.Duration(h.cfg.fallback))
	metrics.LocalPermits.Add(1)
	return 0
}

// Permit 先确认有可派发的任务，再申请令牌。观察模式只记录预计限流，不让任务等待。
func (h *Tracker) Permit(ctx context.Context, scope routing.Scope) (time.Duration, error) {
	r := h.routes[scope]
	if r == nil {
		return 0, errors.New("unregistered dispatch route")
	}
	check, cancel := context.WithTimeout(ctx, time.Second)
	ready, err := h.db.Dispatchable(check, scope)
	cancel()
	if err != nil {
		metrics.StorageErrors.Add(1)
		return 0, err
	}
	if !ready {
		return 0, dispatch.ErrNoWork
	}
	now := time.Now()
	p := h.current(r, now)
	var delay time.Duration
	if p.level != "UNKNOWN" {
		rate := h.cfg.rate
		if p.tight {
			rate = h.cfg.storm
		}
		req, cancel := context.WithTimeout(ctx, redisOpTimeout)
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
			metrics.WouldLimit.Add(1)
		}
		return 0, nil
	}
	if delay > 0 {
		metrics.Limited.Add(1)
	} else {
		metrics.Permits.Add(1)
	}
	return delay, nil
}

// Open 在热点统计关闭时返回 nil，不创建 Redis 客户端。
func Open(cfg Config, routes []routing.Route, db dispatchMonitor) *Tracker {
	if cfg.mode == "" || cfg.mode == "off" {
		return nil
	}
	backend := redisBackend{client: redis.NewClient(cfg.options)}
	h := newHotspots(cfg, routes, backend, backend, db, time.Now())
	h.client = backend.client
	return h
}

func (h *Tracker) Close() error {
	return h.client.Close()
}

package dispatch

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"strconv"
	"sync"
	"time"

	"opspilot/control/internal/routing"
)

type Tuning struct {
	Workers, PerRoute int
	Batch             bool
}

func ParseTuning(get func(string) string) (Tuning, error) {
	var t Tuning
	var err error
	if raw := get("OPSPILOT_ALERT_BATCH_WRITE"); raw != "" {
		t.Batch, err = strconv.ParseBool(raw)
		if err != nil {
			return t, errors.New("invalid OPSPILOT_ALERT_BATCH_WRITE")
		}
	}
	for _, field := range []struct {
		key   string
		value *int
	}{
		{"OPSPILOT_DISPATCH_WORKERS", &t.Workers}, {"OPSPILOT_DISPATCH_PER_ROUTE", &t.PerRoute},
	} {
		if raw := get(field.key); raw != "" {
			*field.value, err = strconv.Atoi(raw)
			if err != nil || *field.value < 1 || *field.value > 64 {
				return t, fmt.Errorf("%s must be 1..64", field.key)
			}
		}
	}
	if t.PerRoute > t.Workers {
		return t, errors.New("route concurrency exceeds configured workers")
	}
	return t, nil
}

// A permit is obtained before Claim. No worker holds a lease while waiting on
// a rate limiter. Delay is a hint to the scheduler, never a job failure.
type Gate interface {
	Permit(context.Context, routing.Scope) (time.Duration, error)
}

type dispatchRoute struct {
	scope                   routing.Scope
	client                  Client
	busy                    int
	claiming                bool
	idleUntil, limitedUntil time.Time
	generation              uint64
}

type Pool struct {
	mu          sync.Mutex
	routes      []dispatchRoute
	next, limit int
	idlePoll    time.Duration
	wake        chan struct{}
	gate        Gate
	store       Store
}

// Start 启动派发并返回提交后的唤醒函数。未配置共享池时，每条路由
// 独占一个 worker，仍按秒轮询，不订阅本机提交。
func Start(ctx context.Context, workers *sync.WaitGroup, routes []routing.Route, t Tuning, store Store, gate Gate) func(routing.Scope, uint64) {
	if t.Workers == 0 {
		for _, route := range routes {
			p := &Pool{
				store: store, gate: gate, limit: 1, idlePoll: time.Second,
				routes: []dispatchRoute{{scope: route.Scope, client: NewClient(route)}},
			}
			workers.Go(func() { p.Worker(ctx) })
		}
		return nil
	}
	p := NewPool(routes, t, store, gate)
	for range t.Workers {
		workers.Go(func() { p.Worker(ctx) })
	}
	return p.Notify
}

func NewPool(routes []routing.Route, t Tuning, store Store, gate Gate) *Pool {
	p := &Pool{
		store: store, gate: gate, limit: t.PerRoute,
		idlePoll: 250 * time.Millisecond, wake: make(chan struct{}, t.Workers),
	}
	if p.limit == 0 {
		p.limit = t.Workers
		if len(routes) > 1 {
			p.limit = max(1, t.Workers-1)
		}
	}
	// All routes can share one bridge host. Keep enough idle HTTP/1
	// connections for the configured workers between bursts, without
	// changing the concurrency limit or the process-wide transport.
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.MaxIdleConnsPerHost = t.Workers
	for _, r := range routes {
		client := NewClient(r)
		client.http.Transport = transport
		p.routes = append(p.routes, dispatchRoute{scope: r.Scope, client: client})
	}
	return p
}

func (p *Pool) signal() {
	select {
	case p.wake <- struct{}{}:
	default:
	}
}

// Only wake as many idle workers as the commit can feed. This is a hint,
// not an in-memory queue: remote commits, backoff and expired leases are
// still discovered by polling and every claim goes through the database.
func (p *Pool) Notify(scope routing.Scope, jobs uint64) {
	p.mu.Lock()
	defer p.mu.Unlock()
	for i := range p.routes {
		r := &p.routes[i]
		if r.scope == scope {
			r.idleUntil = time.Time{}
			r.generation++
			for range min(jobs, uint64(p.limit-r.busy)) {
				p.signal()
			}
			break
		}
	}
}

// The mutex protects only the cursor and slot accounting. Redis, PostgreSQL
// and the HTTP bridge run after it has been released.
func (p *Pool) take(now time.Time) (*dispatchRoute, uint64, time.Duration) {
	p.mu.Lock()
	defer p.mu.Unlock()
	wait := time.Second
	for i := range p.routes {
		n := (p.next + i) % len(p.routes)
		r := &p.routes[n]
		if r.claiming || r.busy >= p.limit {
			continue
		}
		if delay := max(r.idleUntil.Sub(now), r.limitedUntil.Sub(now)); delay > 0 {
			wait = min(wait, delay)
			continue
		}
		p.next = (n + 1) % len(p.routes)
		r.busy++
		r.claiming = p.gate != nil
		return r, r.generation, 0
	}
	return nil, 0, wait
}

// Serialize readiness -> permit -> claim within one process and route. Without
// this, a single new job could consume a token for every idle worker. Release
// the turn before HTTP so multiple deliveries can still run concurrently.
func (p *Pool) claimed(r *dispatchRoute) {
	if p.gate == nil {
		return
	}
	p.mu.Lock()
	r.claiming = false
	p.mu.Unlock()
	p.signal()
}

func (p *Pool) release(r *dispatchRoute, gen uint64, worked bool, delay time.Duration, err error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	r.busy--
	if !worked {
		r.claiming = false
	}
	now := time.Now()
	switch {
	case err != nil:
		r.limitedUntil = now.Add(time.Second)
	case delay > 0:
		if until := now.Add(delay); until.After(r.limitedUntil) {
			r.limitedUntil = until
		}
	case worked:
		r.generation++
		r.idleUntil = time.Time{}
	case gen == r.generation:
		// Poll as well as waking on local commits to discover remote work,
		// expired leases, manual retries and scheduled backoff.
		r.idleUntil = now.Add(p.idlePoll)
	}
	p.signal()
}

func (p *Pool) Worker(ctx context.Context) {
	for ctx.Err() == nil {
		r, gen, wait := p.take(time.Now())
		if r == nil {
			timer := time.NewTimer(wait)
			select {
			case <-ctx.Done():
			case <-p.wake:
			case <-timer.C:
			}
			timer.Stop()
			continue
		}
		job, delay, err := claimNext(ctx, p.store, r.scope, p.gate)
		if job != nil {
			p.claimed(r)
			err = dispatchClaimed(ctx, p.store, job, r.client)
		}
		if err != nil && ctx.Err() == nil {
			slog.Warn("incident dispatch storage operation failed", "code", ErrorCode(err), "claimed", job != nil, "service", r.scope.Service)
		}
		p.release(r, gen, job != nil, delay, err)
	}
}

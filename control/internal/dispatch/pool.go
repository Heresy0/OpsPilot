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

const (
	maxWorkers        = 64
	sharedIdlePoll    = 250 * time.Millisecond
	dedicatedIdlePoll = time.Second
)

type Tuning struct {
	Workers, PerRoute int
	Batch             bool
}

func ParseTuning(get func(string) string) (Tuning, error) {
	var tuning Tuning
	var err error
	if raw := get("OPSPILOT_ALERT_BATCH_WRITE"); raw != "" {
		tuning.Batch, err = strconv.ParseBool(raw)
		if err != nil {
			return tuning, errors.New("invalid OPSPILOT_ALERT_BATCH_WRITE")
		}
	}
	for _, field := range []struct {
		key   string
		value *int
	}{
		{"OPSPILOT_DISPATCH_WORKERS", &tuning.Workers},
		{"OPSPILOT_DISPATCH_PER_ROUTE", &tuning.PerRoute},
	} {
		if raw := get(field.key); raw != "" {
			*field.value, err = strconv.Atoi(raw)
			if err != nil || *field.value < 1 || *field.value > maxWorkers {
				return tuning, fmt.Errorf("%s must be 1..%d", field.key, maxWorkers)
			}
		}
	}
	if tuning.PerRoute > tuning.Workers {
		return tuning, errors.New("route concurrency exceeds configured workers")
	}
	return tuning, nil
}

// Gate 在领取任务前检查配额，避免等待限流时占用租约。返回的等待时间不计作派发失败。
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
func Start(ctx context.Context, workers *sync.WaitGroup, routes []routing.Route, tuning Tuning, store Store, gate Gate) func(routing.Scope, uint64) {
	if tuning.Workers == 0 {
		for _, route := range routes {
			p := &Pool{
				store:    store,
				gate:     gate,
				limit:    1,
				idlePoll: dedicatedIdlePoll,
				routes:   []dispatchRoute{{scope: route.Scope, client: NewClient(route)}},
			}
			workers.Go(func() { p.Worker(ctx) })
		}
		return nil
	}
	p := NewPool(routes, tuning, store, gate)
	for range tuning.Workers {
		workers.Go(func() { p.Worker(ctx) })
	}
	return p.Notify
}

func NewPool(routes []routing.Route, tuning Tuning, store Store, gate Gate) *Pool {
	p := &Pool{
		store:    store,
		gate:     gate,
		limit:    tuning.PerRoute,
		idlePoll: sharedIdlePoll,
		wake:     make(chan struct{}, tuning.Workers),
	}
	if p.limit == 0 {
		p.limit = tuning.Workers
		if len(routes) > 1 {
			// 有多个 worker 时，默认给其他路由至少留一个名额，避免热点服务占满整个池。
			p.limit = max(1, tuning.Workers-1)
		}
	}
	// 多条路由可能共用同一个工作台。复用空闲连接，减少下一波告警到来时重新建连的开销。
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.MaxIdleConnsPerHost = tuning.Workers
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

// Notify 按新增任务数和路由空位唤醒 worker。即使唤醒信号被合并，轮询仍能从数据库领到任务。
func (p *Pool) Notify(scope routing.Scope, jobs uint64) {
	p.mu.Lock()
	defer p.mu.Unlock()
	for i := range p.routes {
		r := &p.routes[i]
		if r.scope == scope {
			r.idleUntil = time.Time{}
			r.generation++
			freeSlots := p.limit - r.busy
			for range min(jobs, uint64(freeSlots)) {
				p.signal()
			}
			break
		}
	}
}

// take 在锁内轮转选择路由并预留名额，释放锁后才访问 Redis、PostgreSQL 和工作台。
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

// 启用配额检查后，同一路由在本进程内串行检查配额和领取任务，防止多次扣减。
// 领取后立即允许下一个 worker 取任务，耗时的 HTTP 派发仍可并行。
func (p *Pool) claimed(r *dispatchRoute) {
	if p.gate == nil {
		return
	}
	p.mu.Lock()
	r.claiming = false
	p.mu.Unlock()
	p.signal()
}

func (p *Pool) release(r *dispatchRoute, generation uint64, claimedJob bool, delay time.Duration, err error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	r.busy--
	if !claimedJob {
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
	case claimedJob:
		r.generation++
		r.idleUntil = time.Time{}
	case generation == r.generation:
		// 只有 generation 没变，才采纳这次空查询的结果，避免覆盖并发到达的唤醒通知。
		// 定期轮询也能发现其他实例提交的任务、到期租约和重试。
		r.idleUntil = now.Add(p.idlePoll)
	}
	p.signal()
}

func (p *Pool) Worker(ctx context.Context) {
	for ctx.Err() == nil {
		r, generation, wait := p.take(time.Now())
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
		p.release(r, generation, job != nil, delay, err)
	}
}

package postgres

import (
	"context"
	"sync"
	"time"

	"opspilot/control/internal/event"
	"opspilot/control/internal/intake"
	"opspilot/control/internal/routing"
)

// Concurrent single-alert webhooks aimed at the same group contend on
// the same advisory lock. With batch writes enabled, combine only those
// already waiting behind its current transaction, without a batching timer.
// Every participant keeps its writer slot (including while it waits), so
// the existing admission cap bounds both the queue and the transaction.
// A failed transaction returns an error to every participant.
type intakeBatches struct {
	mu   sync.Mutex
	tail map[*event.Policy]*intakeBatch
}

type intakeBatch struct {
	started  bool
	signals  []intake.Alert
	received []time.Time
	done     chan struct{}
	err      error
}

func (s *Store) saveSingle(ctx context.Context, scope routing.Scope, route *event.Route, policy *event.Policy, alert intake.Alert, received time.Time) error {
	queue := &s.intakes
	queue.mu.Lock()
	if queue.tail == nil {
		queue.tail = make(map[*event.Policy]*intakeBatch)
	}
	previous := queue.tail[policy]
	if previous != nil && !previous.started {
		previous.signals = append(previous.signals, alert)
		previous.received = append(previous.received, received)
		queue.mu.Unlock()
		<-previous.done
		return previous.err
	}
	batch := &intakeBatch{started: previous == nil, signals: []intake.Alert{alert}, received: []time.Time{received}, done: make(chan struct{})}
	queue.tail[policy] = batch
	queue.mu.Unlock()
	if previous != nil {
		<-previous.done
		queue.mu.Lock()
		batch.started = true
		queue.mu.Unlock()
	}
	batch.err = s.saveGrouped(ctx, scope, route, orderAlerts(batch.signals), batch.signals, batch.received)
	queue.mu.Lock()
	if queue.tail[policy] == batch {
		delete(queue.tail, policy)
	}
	close(batch.done)
	queue.mu.Unlock()
	return batch.err
}

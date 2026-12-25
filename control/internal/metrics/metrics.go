// Package metrics 汇总接收、存储和派发指标，输出 Prometheus 文本。
package metrics

import (
	"fmt"
	"io"
	"sync/atomic"
	"time"
)

var Accepted, Ignored, Rejected, Deliveries atomic.Uint64

var Dropped, HotspotQueries, HotspotReads, HotspotErrors, Limited, WouldLimit, Permits, LocalPermits atomic.Uint64

// 指标维度保持有界，避免将负责人或告警 ID 作为标签。
var (
	NewInstances, NewMembers, NewEvents, ManualJobs, ExpiryJobs, FiringJobs       atomic.Uint64
	IntakeLatency, DeliveryLatency, WaitLatency                                   latency
	ReceivedBatches, FailedBatches, incomingEntries, TruncatedEntries             atomic.Uint64
	Delivered, NewJobs, Refused, StorageErrors                                    atomic.Uint64
	ClockRegressions                                                              atomic.Uint64
	IntakeTimeouts, UncertainCommits, Retries, PermanentFailures, MissingReceipts atomic.Uint64
	InFlight                                                                      atomic.Int64
	batchSizes                                                                    [len(batchBounds) + 1]atomic.Uint64
)

var batchBounds = [...]int{1, 5, 10, 20, 50, 100}

func ObserveBatch(n int) {
	incomingEntries.Add(uint64(n))
	i := 0
	for i < len(batchBounds) && n > batchBounds[i] {
		i++
	}
	batchSizes[i].Add(1)
}

func renderBatchSizes(w io.Writer) {
	fmt.Fprintln(w, "# TYPE opspilot_intake_batch_entries histogram")
	var total uint64
	for i, n := range batchBounds {
		total += batchSizes[i].Load()
		fmt.Fprintf(w, "opspilot_intake_batch_entries_bucket{le=\"%d\"} %d\n", n, total)
	}
	total += batchSizes[len(batchBounds)].Load()
	fmt.Fprintf(w, "opspilot_intake_batch_entries_bucket{le=\"+Inf\"} %d\nopspilot_intake_batch_entries_count %d\nopspilot_intake_batch_entries_sum %d\n", total, total, incomingEntries.Load())
}

// 两个直方图都为超过最大边界的样本额外保留一个 +Inf 桶。
var latencyBounds = [...]time.Duration{
	time.Millisecond, 5 * time.Millisecond, 10 * time.Millisecond,
	25 * time.Millisecond, 50 * time.Millisecond, 100 * time.Millisecond,
	200 * time.Millisecond, 500 * time.Millisecond, time.Second,
	5 * time.Second, 10 * time.Second, time.Minute,
}

type latency struct {
	bins [len(latencyBounds) + 1]atomic.Uint64
	sum  atomic.Int64
}

func (h *latency) Observe(d time.Duration) {
	h.sum.Add(int64(d))
	i := 0
	for i < len(latencyBounds) && d > latencyBounds[i] {
		i++
	}
	h.bins[i].Add(1)
}

func (h *latency) render(w io.Writer, name string) {
	fmt.Fprintf(w, "# TYPE %s histogram\n", name)
	var total uint64
	for i, b := range latencyBounds {
		total += h.bins[i].Load()
		fmt.Fprintf(w, "%s_bucket{le=\"%g\"} %d\n", name, b.Seconds(), total)
	}
	total += h.bins[len(latencyBounds)].Load()
	fmt.Fprintf(w, "%s_bucket{le=\"+Inf\"} %d\n%s_count %d\n%s_sum %g\n",
		name, total, name, total, name, time.Duration(h.sum.Load()).Seconds())
}

// Database 是本次 Prometheus 抓取时的 PostgreSQL 快照。
type Database struct {
	OldestSeconds   float64
	Depth, Failed   int64
	WaitingLocks    int
	BusyConnections int32
	PoolWait        time.Duration
}

func Render(w io.Writer, db Database, health string) {
	fmt.Fprintf(w, "opspilot_db_waiting_locks %d\n", db.WaitingLocks)
	fmt.Fprintf(w, "opspilot_oldest_dispatch_seconds %.3f\nopspilot_dispatch_depth %d\nopspilot_dispatch_failed %d\n", db.OldestSeconds, db.Depth, db.Failed)
	for name, c := range map[string]*atomic.Uint64{
		"alert_instances": &NewInstances, "event_members": &NewMembers, "events_created": &NewEvents,
		"dispatch_manual": &ManualJobs, "dispatch_expiry": &ExpiryJobs, "dispatch_firing": &FiringJobs,
		"alerts_accepted": &Accepted, "alerts_ignored": &Ignored, "dispatch_attempts": &Deliveries,
		"dispatch_failures": &Rejected, "dispatch_completed": &Delivered, "dispatch_created": &NewJobs,
		"intake_requests": &ReceivedBatches, "intake_failures": &FailedBatches, "intake_entries": &incomingEntries,
		"intake_truncated": &TruncatedEntries, "intake_busy": &Refused, "dispatch_db_errors": &StorageErrors,
		"hotspot_dropped": &Dropped, "hotspot_queries": &HotspotQueries, "hotspot_reads": &HotspotReads,
		"hotspot_errors": &HotspotErrors, "dispatch_limited": &Limited, "dispatch_would_limit": &WouldLimit,
		"dispatch_permits": &Permits, "dispatch_local_permits": &LocalPermits,
		"dispatch_clock_regressions": &ClockRegressions,
		"intake_timeouts":            &IntakeTimeouts, "intake_commit_unknown": &UncertainCommits,
		"dispatch_retries": &Retries, "dispatch_permanent_failures": &PermanentFailures, "dispatch_receipt_unknown": &MissingReceipts,
	} {
		fmt.Fprintf(w, "opspilot_%s_total %d\n", name, c.Load())
	}
	degraded := 0
	if health == "degraded" || health == "warming" {
		degraded = 1
	}
	fmt.Fprintf(w, "opspilot_hotspot_degraded %d\n", degraded)
	fmt.Fprintf(w, "opspilot_dispatch_inflight %d\n", InFlight.Load())
	renderBatchSizes(w)
	IntakeLatency.render(w, "opspilot_intake_seconds")
	DeliveryLatency.render(w, "opspilot_bridge_seconds")
	WaitLatency.render(w, "opspilot_dispatch_wait_seconds")
	fmt.Fprintf(w, "opspilot_db_busy_connections %d\nopspilot_db_pool_wait_seconds_total %g\n",
		db.BusyConnections, db.PoolWait.Seconds())
}

package main

import (
	"fmt"
	"io"
	"net/http"
	"sync/atomic"
	"time"
)

// Keep only bounded counters. Neither owner nor alert identity is a metric label.
var (
	newInstances, newMembers, newEvents, manualJobs, expiryJobs, firingJobs       atomic.Uint64
	intakeLatency, deliveryLatency, waitLatency                                   latency
	receivedBatches, failedBatches, incomingEntries, truncatedEntries             atomic.Uint64
	delivered, newJobs, refused, storageErrors                                    atomic.Uint64
	clockRegressions                                                              atomic.Uint64
	intakeTimeouts, uncertainCommits, retries, permanentFailures, missingReceipts atomic.Uint64
	inFlight                                                                      atomic.Int64
	batchSizes                                                                    [7]atomic.Uint64
)

var batchBounds = [...]int{1, 5, 10, 20, 50, 100}

func observeBatch(n int) {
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

var bounds = [...]time.Duration{time.Millisecond, 5 * time.Millisecond, 10 * time.Millisecond, 25 * time.Millisecond, 50 * time.Millisecond, 100 * time.Millisecond, 200 * time.Millisecond, 500 * time.Millisecond, time.Second, 5 * time.Second, 10 * time.Second, time.Minute}

type latency struct {
	bins [len(bounds) + 1]atomic.Uint64
	sum  atomic.Int64
}

func (h *latency) observe(d time.Duration) {
	h.sum.Add(int64(d))
	i := 0
	for i < len(bounds) && d > bounds[i] {
		i++
	}
	h.bins[i].Add(1)
}

func (h *latency) render(w io.Writer, name string) {
	fmt.Fprintf(w, "# TYPE %s histogram\n", name)
	var total uint64
	for i, b := range bounds {
		total += h.bins[i].Load()
		fmt.Fprintf(w, "%s_bucket{le=\"%g\"} %d\n", name, b.Seconds(), total)
	}
	total += h.bins[len(bounds)].Load()
	fmt.Fprintf(w, "%s_bucket{le=\"+Inf\"} %d\n%s_count %d\n%s_sum %g\n",
		name, total, name, total, name, time.Duration(h.sum.Load()).Seconds())
}

func renderMetrics(w http.ResponseWriter, s *PostgresStore) {
	for name, c := range map[string]*atomic.Uint64{
		"alert_instances": &newInstances, "event_members": &newMembers, "events_created": &newEvents,
		"dispatch_manual": &manualJobs, "dispatch_expiry": &expiryJobs, "dispatch_firing": &firingJobs,
		"alerts_accepted": &accepted, "alerts_ignored": &ignored, "dispatch_attempts": &deliveries,
		"dispatch_failures": &rejected, "dispatch_completed": &delivered, "dispatch_created": &newJobs,
		"intake_requests": &receivedBatches, "intake_failures": &failedBatches, "intake_entries": &incomingEntries,
		"intake_truncated": &truncatedEntries, "intake_busy": &refused, "dispatch_db_errors": &storageErrors,
		"hotspot_dropped": &dropped, "hotspot_queries": &hotspotQueries, "hotspot_reads": &hotspotReads,
		"hotspot_errors": &hotspotErrors, "dispatch_limited": &limited, "dispatch_would_limit": &wouldLimit,
		"dispatch_permits": &permits, "dispatch_local_permits": &localPermits,
		"dispatch_clock_regressions": &clockRegressions,
		"intake_timeouts":            &intakeTimeouts, "intake_commit_unknown": &uncertainCommits,
		"dispatch_retries": &retries, "dispatch_permanent_failures": &permanentFailures, "dispatch_receipt_unknown": &missingReceipts,
	} {
		fmt.Fprintf(w, "opspilot_%s_total %d\n", name, c.Load())
	}
	degraded := 0
	if status := s.heat.health(); status == "degraded" || status == "warming" {
		degraded = 1
	}
	fmt.Fprintf(w, "opspilot_hotspot_degraded %d\n", degraded)
	fmt.Fprintf(w, "opspilot_dispatch_inflight %d\n", inFlight.Load())
	renderBatchSizes(w)
	intakeLatency.render(w, "opspilot_intake_seconds")
	deliveryLatency.render(w, "opspilot_bridge_seconds")
	waitLatency.render(w, "opspilot_dispatch_wait_seconds")
	stats := s.pool.Stat()
	fmt.Fprintf(w, "opspilot_db_busy_connections %d\nopspilot_db_pool_wait_seconds_total %g\n",
		stats.AcquiredConns(), stats.EmptyAcquireWaitTime().Seconds())
}

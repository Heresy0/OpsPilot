package main

import (
	"context"
	"crypto/rand"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
)

type eventState struct {
	id, primary, status, severity, peak, seal, version string
	policy                                             eventPolicy
	revision                                           int64
	active, total                                      int
	opened, deadline, first, last                      time.Time
	sealed, resolved                                   *time.Time
	levels                                             map[string]int
	ticketed, dirty                                    bool
}

type occurrenceKey struct {
	fingerprint string
	start       time.Time
}
type occurrenceState struct {
	id, event, status, severity string
	fresh                       bool
}

func keyFor(a Alert) occurrenceKey { return occurrenceKey{a.Fingerprint, a.StartsAt.UTC()} }

func newID() string {
	var b [16]byte
	rand.Read(b[:])
	b[6] = b[6]&15 | 64
	b[8] = b[8]&63 | 128
	return fmt.Sprintf("%x-%x-%x-%x-%x", b[:4], b[4:6], b[6:8], b[8:10], b[10:])
}

var levels = []string{"low", "medium", "unknown", "high", "critical"}

// Insert or lock each occurrence in stable order. ON CONFLICT locks the
// existing row even when the false predicate prevents an update. RETURNING
// therefore yields only newly inserted IDs, which cannot have members yet.
// Read conflicts in a second command so it sees a concurrent first writer's
// committed association even if the insert had to wait for that writer.
func reserveOccurrences(ctx context.Context, tx pgx.Tx, scope Scope, ordered []Alert) (map[occurrenceKey]*occurrenceState, error) {
	var reserve, existing pgx.Batch
	occurrences := map[occurrenceKey]*occurrenceState{}
	for _, a := range ordered {
		key := keyFor(a)
		if occurrences[key] != nil {
			continue
		}
		row := &occurrenceState{status: a.Status, severity: a.Severity}
		occurrences[key] = row
		args := alertArgs(scope, a)
		reserve.Queue(`INSERT INTO opspilot_control.alerts
            (source,service,environment,version,fingerprint,name,severity,status,starts_at,starts_at_ns,ends_at,ends_at_ns)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12) ON CONFLICT
            (source,service,environment,fingerprint,starts_at,starts_at_ns)
            DO UPDATE SET status=EXCLUDED.status WHERE false
            RETURNING id::text`, args...).QueryRow(func(r pgx.Row) error {
			err := r.Scan(&row.id)
			if err == nil {
				row.fresh = true
				return nil
			}
			if !errors.Is(err, pgx.ErrNoRows) {
				return err
			}
			// The equal bounds describe exactly one non-null occurrence key.
			// Keep fingerprint first in this index range. With separate equality
			// predicates on a new database, PostgreSQL may scan alerts_scope_time
			// and filter every other fingerprint at the same instant.
			existing.Queue(`SELECT a.id::text,a.status,a.severity,
                coalesce((SELECT m.event_id::text FROM opspilot_control.event_alerts m WHERE m.alert_id=a.id),'')
                FROM opspilot_control.alerts a
                WHERE a.source=$1 AND a.service=$2 AND a.environment=$3
                AND (a.fingerprint,a.starts_at,a.starts_at_ns) BETWEEN ($4,$5,$6) AND ($4,$5,$6)`,
				scope.Source, scope.Service, scope.Environment, a.Fingerprint, args[8], args[9]).QueryRow(func(r pgx.Row) error {
				return r.Scan(&row.id, &row.status, &row.severity, &row.event)
			})
			return nil
		})
	}
	if err := tx.SendBatch(ctx, &reserve).Close(); err != nil {
		return nil, err
	}
	if existing.Len() > 0 {
		if err := tx.SendBatch(ctx, &existing).Close(); err != nil {
			return nil, err
		}
	}
	return occurrences, nil
}

const eventColumns = `e.id::text,e.primary_alert_id::text,e.service_version,e.policy_snapshot,e.revision,e.status,e.severity,e.peak_severity,
    e.active_count,e.total_count,e.opened_at,e.accept_until,e.sealed_at,coalesce(e.seal_reason,''),e.resolved_at,
    EXISTS(SELECT FROM opspilot_control.incident_jobs j WHERE j.event_id=e.id)`

func readEvent(r pgx.Row) (*eventState, error) {
	e := &eventState{levels: map[string]int{}}
	err := r.Scan(&e.id, &e.primary, &e.version, &e.policy, &e.revision, &e.status, &e.severity, &e.peak, &e.active, &e.total, &e.opened, &e.deadline, &e.sealed, &e.seal, &e.resolved, &e.ticketed)
	return e, err
}

// Lock every affected event before sampling current member counts. A separate
// read after the locks also sees jobs committed by racing operators or sweeps.
func (s *PostgresStore) lockGroups(ctx context.Context, tx pgx.Tx, scope Scope, route *eventRoute, ordered []Alert, occurrences map[occurrenceKey]*occurrenceState) (map[string]*eventState, map[string]*eventState, error) {
	ids := []string{}
	names := []string{}
	for _, a := range ordered {
		o := occurrences[keyFor(a)]
		if o.event != "" && (route.owner == "" || route.tenant == "") {
			return nil, nil, errors.New("event member requires a registered owner")
		}
		if o.event != "" && o.status == "firing" && (a.Status != o.status || a.Severity != o.severity) {
			ids = append(ids, o.event)
		}
		if p := route.policies[a.Name]; p != nil && o.fresh && a.Status == "firing" {
			names = append(names, p.Name)
		}
	}
	groups, events := map[string]*eventState{}, map[string]*eventState{}
	if len(ids)+len(names) == 0 {
		return groups, events, nil
	}
	// An empty group has no event row yet. Serialize only competing group
	// creators; a hash collision merely adds contention, never membership.
	if len(names) > 0 {
		slices.Sort(names)
		names = slices.Compact(names)
		keys := make([]string, len(names))
		for i, name := range names {
			keys[i] = strings.Join([]string{scope.Source, scope.Service, scope.Environment, scope.Version, name}, "/")
		}
		if _, err := tx.Exec(ctx, `SELECT pg_advisory_xact_lock(hashtextextended(k, 7812))
            FROM (SELECT k FROM unnest($1::text[]) k ORDER BY k) keys`, keys); err != nil {
			return nil, nil, err
		}
	}
	rows, err := tx.Query(ctx, `SELECT `+eventColumns+` FROM opspilot_control.events e
        WHERE e.source=$1 AND e.service=$2 AND e.environment=$3 AND e.tenant_id=$4 AND e.owner_id=$5 AND
          (e.id=ANY($6::uuid[]) OR (e.service_version=$7 AND e.policy=ANY($8::text[]) AND e.sealed_at IS NULL))
        ORDER BY e.id FOR UPDATE OF e`, scope.Source, scope.Service, scope.Environment, route.tenant, route.owner, ids, scope.Version, names)
	if err != nil {
		return nil, nil, err
	}
	defer rows.Close()
	for rows.Next() {
		e, err := readEvent(rows)
		if err != nil {
			return nil, nil, err
		}
		events[e.id] = e
	}
	if err := rows.Err(); err != nil {
		return nil, nil, err
	}
	for _, id := range ids {
		if events[id] == nil {
			return nil, nil, errors.New("member scope changed")
		}
	}
	if len(events) == 0 {
		return groups, events, nil
	}
	ids = ids[:0]
	for id, e := range events {
		if e.sealed == nil && e.version == scope.Version {
			groups[e.policy.Name] = e
		}
		if !s.memberStats.load(e) {
			ids = append(ids, id)
		}
	}
	if len(ids) == 0 {
		return groups, events, nil
	}
	// Use exact source timestamps including the sub-microsecond remainder.
	rows, err = tx.Query(ctx, `SELECT e.id::text,j.id IS NOT NULL,a.severity,a.status,
            min(a.starts_at),max(a.starts_at),count(*),
            (array_agg(a.starts_at_ns ORDER BY a.starts_at,a.starts_at_ns))[1],
            (array_agg(a.starts_at_ns ORDER BY a.starts_at DESC,a.starts_at_ns DESC))[1]
        FROM opspilot_control.events e JOIN opspilot_control.event_alerts m ON e.id=m.event_id
        JOIN opspilot_control.alerts a ON m.alert_id=a.id
        LEFT JOIN opspilot_control.incident_jobs j ON j.event_id=e.id
        WHERE e.id=ANY($1::uuid[]) GROUP BY e.id,j.id,a.severity,a.status`, ids)
	if err != nil {
		return nil, nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var id, level, status string
		var first, last time.Time
		var n, ns, endNS int
		var ticketed bool
		if err := rows.Scan(&id, &ticketed, &level, &status, &first, &last, &n, &ns, &endNS); err != nil {
			return nil, nil, err
		}
		e := events[id]
		e.ticketed = ticketed
		first, last = first.Add(time.Duration(ns)), last.Add(time.Duration(endNS))
		if e.first.IsZero() || first.Before(e.first) {
			e.first = first
		}
		if last.After(e.last) {
			e.last = last
		}
		if status == "firing" {
			e.levels[level] = n
		}
	}
	return groups, events, rows.Err()
}

type eventBatch struct {
	scope                 Scope
	route                 *eventRoute
	now                   time.Time
	sql                   pgx.Batch
	delta                 map[string]counts
	jobs, expired, manual uint64
}

func (b *eventBatch) log(e *eventState, action, reason, alert, job string, occurred time.Time) {
	tick, ns := timeParts(occurred)
	b.sql.Queue(`INSERT INTO opspilot_control.event_timeline
        (event_id,revision,action,reason,alert_id,job_id,occurred_at,occurred_at_ns,received_at)
        VALUES ($1,$2,$3,$4,NULLIF($5,'')::uuid,NULLIF($6,'')::uuid,$7,$8,$9)`,
		e.id, e.revision, action, reason, alert, job, tick, ns, b.now)
}

func (b *eventBatch) persist(e *eventState) {
	b.sql.Queue(`UPDATE opspilot_control.events SET revision=$2,status=$3,severity=$4,peak_severity=$5,
        active_count=$6,total_count=$7,updated_at=$8,sealed_at=$9,seal_reason=nullif($10,''),resolved_at=$11
        WHERE id=$1`, e.id, e.revision, e.status, e.severity, e.peak, e.active, e.total, b.now, e.sealed, e.seal, e.resolved)
}

// Caller owns the event lock or has just created this event. The job and
// timeline are visible together, even if the receiver exits before waking a worker.
func (b *eventBatch) ticket(e *eventState, alert, reason string) string {
	if e.ticketed || reason == "" {
		return ""
	}
	job := newID()
	b.sql.Queue(`INSERT INTO opspilot_control.incident_jobs
        (id,alert_id,trigger_name,trigger_severity,event_id,event_revision,ticket_reason)
        SELECT $1,a.id,m.trigger_name,a.severity,m.event_id,$4,$5
        FROM opspilot_control.alerts a JOIN opspilot_control.event_alerts m ON m.alert_id=a.id
        WHERE m.event_id=$2 AND a.id=$3`, job, e.id, alert, e.revision, reason)
	if reason != "manual" {
		b.log(e, "ticket_requested", reason, "", job, b.now)
	}
	e.ticketed = true
	b.jobs++
	if reason == "expiry" {
		b.expired++
	}
	if reason == "manual" {
		b.manual++
	}
	return job
}

func (b *eventBatch) seal(e *eventState, reason string) {
	if e.sealed != nil {
		return
	}
	at := b.now
	e.sealed = &at
	e.seal = reason
	b.log(e, "sealed", reason, "", "", at)
}

func (b *eventBatch) expire(e *eventState) {
	if b.now.Before(e.deadline) || e.sealed != nil && (e.ticketed || e.active == 0 || e.policy.Mode != "threshold") {
		return
	}
	e.revision++
	b.seal(e, "expired")
	b.ticket(e, e.primary, e.policy.ticket("", e.active, true))
	b.persist(e)
}

func (b *eventBatch) open(p *eventPolicy, o *occurrenceState, a Alert) *eventState {
	e := &eventState{id: newID(), version: b.scope.Version, primary: o.id, policy: *p, opened: b.now, deadline: b.now.Add(time.Duration(p.Window) * time.Second),
		status: "firing", severity: a.Severity, peak: a.Severity, levels: map[string]int{}, first: a.StartsAt, last: a.StartsAt}
	b.sql.Queue(`INSERT INTO opspilot_control.events
        (id,tenant_id,owner_id,source,service,environment,service_version,policy,policy_revision,policy_snapshot,
        primary_alert_id,status,severity,peak_severity,active_count,total_count,opened_at,accept_until,updated_at)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,'firing',$12,$12,1,1,$13,$14,$13)`,
		e.id, b.route.tenant, b.route.owner, b.scope.Source, b.scope.Service, b.scope.Environment, b.scope.Version, p.Name, p.Revision, p, o.id, a.Severity, e.opened, e.deadline)
	return e
}

func (b *eventBatch) change(e *eventState, o *occurrenceState, a Alert) {
	e.revision++
	if o.fresh {
		why := "policy_match"
		if e.total == 0 {
			why = "first_firing"
		}
		o.event = e.id
		b.sql.Queue(`INSERT INTO opspilot_control.event_alerts
            (event_id,alert_id,joined_at,join_reason,trigger_name,trigger_severity) VALUES ($1,$2,$3,$4,$5,$6)`,
			e.id, o.id, b.now, why, a.Name, a.Severity)
		b.log(e, "member_added", why, o.id, "", a.StartsAt)
		if a.StartsAt.Before(e.first) {
			e.first = a.StartsAt
		}
		if a.StartsAt.After(e.last) {
			e.last = a.StartsAt
		}
		e.total++
		e.active++
	} else {
		e.levels[o.severity]--
		if a.Status == "resolved" {
			e.active--
			b.log(e, "member_resolved", "resolved", o.id, "", *a.EndsAt)
		} else {
			b.log(e, "severity_changed", a.Severity, o.id, "", b.now)
		}
	}
	if a.Status == "firing" {
		e.levels[a.Severity]++
		if slices.Index(levels, a.Severity) > slices.Index(levels, e.peak) {
			e.peak = a.Severity
		}
	}
	for _, level := range levels {
		if e.levels[level] > 0 {
			e.severity = level
		}
	}
	if e.active == 0 {
		at := b.now
		e.status = "resolved"
		e.resolved = &at
		b.seal(e, "resolved")
	}
	// Persist sealing before any later notification can open the next group.
	if e.sealed != nil {
		b.persist(e)
		e.dirty = false
	} else {
		e.dirty = true
	}
}

func (b *eventBatch) apply(a Alert, o *occurrenceState, groups, events map[string]*eventState) error {
	if a.Status == "resolved" && a.EndsAt == nil {
		return errors.New("missing resolution time")
	}
	c := b.delta[a.Name]
	if a.Status == "firing" {
		c.Firing++
	} else {
		c.Resolved++
	}
	defer func() { b.delta[a.Name] = c }()
	if o.fresh {
		c.NewInstances++
	} else {
		if o.status == "resolved" {
			return nil
		}
		if o.event != "" && o.status == a.Status && o.severity == a.Severity {
			return nil
		}
		args := alertArgs(b.scope, a)
		b.sql.Queue(`UPDATE opspilot_control.alerts SET status=$2,severity=$3,ends_at=$4,ends_at_ns=$5,
            name=CASE WHEN $6 THEN name ELSE $7 END,updated_at=$8 WHERE id=$1`,
			o.id, a.Status, a.Severity, args[10], args[11], o.event != "", a.Name, b.now)
	}
	e := events[o.event]
	if o.fresh && a.Status == "firing" {
		p := b.route.policies[a.Name]
		if p != nil {
			e = groups[p.Name]
			if e != nil && e.sealed == nil {
				if !e.policy.matches(*p) {
					return errors.New("conflicting event policy revision")
				}
				b.expire(e)
			}
			if e == nil || e.sealed != nil {
				e = b.open(p, o, a)
				groups[p.Name], events[e.id] = e, e
				c.NewEvents++
			} else if !p.accepts(a.StartsAt, e.first, e.last) {
				e.revision++
				e.dirty = true
				b.log(e, "member_excluded", "source_window:"+o.id, "", "", b.now)
				e = nil
			}
		}
		if e == nil {
			b.sql.Queue(`INSERT INTO opspilot_control.incident_jobs(alert_id,trigger_name,trigger_severity,trigger_ends_at,trigger_ends_at_ns)
                SELECT id,name,severity,ends_at,ends_at_ns FROM opspilot_control.alerts WHERE id=$1`, o.id)
			c.NewJobs++
			b.jobs++
		} else {
			c.NewMembers++
		}
	}
	if e != nil {
		b.expire(e)
		b.change(e, o, a)
		if a.Status == "firing" && b.ticket(e, o.id, e.policy.ticket(a.Severity, e.active, false)) != "" {
			c.NewJobs++
		}
	}
	o.fresh, o.status, o.severity = false, a.Status, a.Severity
	return nil
}

func hasNewOccurrence(items map[occurrenceKey]*occurrenceState) bool {
	for _, o := range items {
		if o.fresh {
			return true
		}
	}
	return false
}

func (s *PostgresStore) saveGrouped(ctx context.Context, scope Scope, route *eventRoute, ordered, inputs []Alert, receipts []time.Time) error {
	received := receipts[0]
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return err
	}
	defer tx.Rollback(ctx)
	occurrences, err := reserveOccurrences(ctx, tx, scope, ordered)
	if err != nil {
		return err
	}
	groups, events, err := s.lockGroups(ctx, tx, scope, route, ordered, occurrences)
	if err != nil {
		return err
	}
	b := eventBatch{scope: scope, route: route, delta: map[string]counts{}}
	if len(events) > 0 || hasNewOccurrence(occurrences) {
		if err = tx.QueryRow(ctx, "SELECT clock_timestamp()").Scan(&b.now); err != nil {
			return err
		}
	} else {
		b.now = received
	}
	// Keep the original HTTP reception time for each hotspot bucket.
	var deltas []map[string]counts
	for i, a := range inputs {
		if i > 0 && len(receipts) > 1 {
			deltas = append(deltas, b.delta)
			b.delta = map[string]counts{}
		}
		if err = b.apply(a, occurrences[keyFor(a)], groups, events); err != nil {
			return err
		}
	}
	for _, e := range events {
		if e.dirty {
			b.persist(e)
		}
	}
	if err := b.commit(ctx, s, tx, receipts[len(receipts)-1]); err != nil {
		return err
	}
	s.memberStats.remember(events)
	for i, delta := range deltas {
		s.committed(scope, receipts[i], delta, 0)
	}
	return nil
}

func (b *eventBatch) commit(ctx context.Context, s *PostgresStore, tx pgx.Tx, received time.Time) error {
	if b.sql.Len() > 0 {
		if err := tx.SendBatch(ctx, &b.sql).Close(); err != nil {
			return err
		}
	}
	if err := tx.Commit(ctx); err != nil {
		if !errors.Is(err, pgx.ErrTxCommitRollback) {
			uncertainCommits.Add(1)
		}
		return err
	}
	expiryJobs.Add(b.expired)
	manualJobs.Add(b.manual)
	s.committed(b.scope, received, b.delta, b.jobs)
	return nil
}

const needsExpiry = `(e.sealed_at IS NULL OR (e.active_count>0 AND e.policy_snapshot->>'ticket_mode'='threshold'
    AND NOT EXISTS(SELECT FROM opspilot_control.incident_jobs j WHERE j.event_id=e.id)))`

// All registered routes, including disabled ones with no startup history,
// must pick up future work. When nothing is due use just one snapshot per
// tick. The locked query below rechecks each candidate before changing it.
func (s *PostgresStore) dueScopes(ctx context.Context) ([]Scope, error) {
	rows, err := s.pool.Query(ctx, `SELECT DISTINCT e.source,e.service,e.environment
        FROM opspilot_control.events e WHERE e.accept_until <= statement_timestamp() AND `+needsExpiry)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	due := map[[3]string]bool{}
	for rows.Next() {
		var k [3]string
		if err := rows.Scan(&k[0], &k[1], &k[2]); err != nil {
			return nil, err
		}
		due[k] = true
	}
	var scopes []Scope
	for scope := range s.events {
		if due[[3]string{scope.Source, scope.Service, scope.Environment}] {
			scopes = append(scopes, scope)
		}
	}
	return scopes, rows.Err()
}

func (s *PostgresStore) sweep(ctx context.Context, scope Scope) (int, error) {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return 0, err
	}
	defer tx.Rollback(ctx)
	b := eventBatch{scope: scope}
	if err = tx.QueryRow(ctx, "SELECT clock_timestamp()").Scan(&b.now); err != nil {
		return 0, err
	}
	rows, err := tx.Query(ctx, `SELECT e.id::text FROM opspilot_control.events e
        WHERE source=$1 AND service=$2 AND environment=$3 AND accept_until <= $4
          AND `+needsExpiry+`
        ORDER BY accept_until,id LIMIT 64 FOR UPDATE OF e SKIP LOCKED`, scope.Source, scope.Service, scope.Environment, b.now)
	if err != nil {
		return 0, err
	}
	// Read the job after the event lock. A concurrent manual ticket may
	// have committed between the initial statement snapshot and row locking.
	ids, err := pgx.CollectRows(rows, pgx.RowTo[string])
	if err != nil || len(ids) == 0 {
		return 0, err
	}
	rows, err = tx.Query(ctx, `SELECT `+eventColumns+` FROM opspilot_control.events e WHERE e.id=ANY($1::uuid[]) ORDER BY e.id`, ids)
	if err != nil {
		return 0, err
	}
	defer rows.Close()
	for rows.Next() {
		e, err := readEvent(rows)
		if err != nil {
			return 0, err
		}
		b.expire(e)
	}
	if err := rows.Err(); err != nil {
		return 0, err
	}
	return len(ids), b.commit(ctx, s, tx, b.now)
}

func (s *PostgresStore) sweepEvents(ctx context.Context) {
	ticker := time.NewTicker(time.Second)
	defer ticker.Stop()
	for {
		probe, stop := context.WithTimeout(ctx, 3*time.Second)
		scopes, err := s.dueScopes(probe)
		stop()
		if err != nil && ctx.Err() == nil {
			storageErrors.Add(1)
			slog.Warn("event expiry probe deferred", "error", dispatchError(err))
		}
		for _, scope := range scopes {
			run, cancel := context.WithTimeout(ctx, 3*time.Second)
			for run.Err() == nil {
				n, err := s.sweep(run, scope)
				if err != nil && ctx.Err() == nil {
					storageErrors.Add(1)
					slog.Warn("event expiry deferred", "error", dispatchError(err))
				}
				if err != nil || n < 64 {
					break
				}
			}
			cancel()
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

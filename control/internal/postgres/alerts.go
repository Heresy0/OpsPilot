package postgres

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"

	"opspilot/control/internal/event"
	"opspilot/control/internal/intake"
	"opspilot/control/internal/metrics"
	"opspilot/control/internal/postgres/db"
	"opspilot/control/internal/routing"
)

// PostgreSQL timestamps have microsecond precision. Keep the remainder for exact
// occurrence identity, immutable dispatch payloads, and deployment ordering.
func timeParts(t time.Time) (time.Time, int16) {
	return t.UTC().Truncate(time.Microsecond), int16(t.Nanosecond() % 1000)
}

// Only a newly inserted firing is safe to dispatch independently. An
// existing occurrence may belong to an event created by another receiver,
// including one that committed while this INSERT waited for its key.
const insertOccurrence = `
WITH occurrence AS (
    INSERT INTO opspilot_control.alerts (
        source, service, environment, version, fingerprint, name, severity, status,
        starts_at, starts_at_ns, ends_at, ends_at_ns
    )
`

const dispatchNew = `
    ON CONFLICT (source, service, environment, fingerprint, starts_at, starts_at_ns) DO NOTHING
    RETURNING id, name, severity, ends_at, ends_at_ns
)
INSERT INTO opspilot_control.incident_jobs (alert_id, trigger_name, trigger_severity, trigger_ends_at, trigger_ends_at_ns)
SELECT id, name, severity, ends_at, ends_at_ns FROM occurrence
`

const saveAlertSQL = insertOccurrence + `
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
` + dispatchNew

// One statement for the entire sorted batch. WITH ORDINALITY retains the
// exact same lock order as the serial writer, independent of DB collation.
const saveBatchSQL = insertOccurrence + `
    SELECT $1, $2, $3, $4, fp, name, severity, 'firing', started, ns, ended, end_ns
    FROM unnest($5::text[], $6::text[], $7::text[], $8::timestamptz[],
                $9::smallint[], $10::timestamptz[], $11::smallint[])
        WITH ORDINALITY AS batch(fp,name,severity,started,ns,ended,end_ns,ord)
    ORDER BY ord
` + dispatchNew

func batchArgs(scope routing.Scope, alerts []intake.Alert) []any {
	n := len(alerts)
	fingerprints, names, levels := make([]string, n), make([]string, n), make([]string, n)
	starts, ns := make([]time.Time, n), make([]int16, n)
	ends, endNS := make([]*time.Time, n), make([]*int16, n)
	for i, a := range alerts {
		fingerprints[i], names[i], levels[i] = a.Fingerprint, a.Name, a.Severity
		starts[i], ns[i] = timeParts(a.StartsAt)
		if a.EndsAt != nil {
			at, remainder := timeParts(*a.EndsAt)
			ends[i], endNS[i] = &at, &remainder
		}
	}
	return []any{scope.Source, scope.Service, scope.Environment, scope.Version,
		fingerprints, names, levels, starts, ns, ends, endNS}
}

func alertArgs(scope routing.Scope, alert intake.Alert) []any {
	startsAt, startsAtNS := timeParts(alert.StartsAt)
	var endsAt *time.Time
	var endsAtNS *int16
	if alert.EndsAt != nil {
		at, ns := timeParts(*alert.EndsAt)
		endsAt, endsAtNS = &at, &ns
	}
	return []any{
		scope.Source, scope.Service, scope.Environment, scope.Version,
		alert.Fingerprint, alert.Name, alert.Severity, alert.Status,
		startsAt, startsAtNS, endsAt, endsAtNS}
}

func orderAlerts(alerts []intake.Alert) []intake.Alert {
	// Lock occurrences in a consistent order across overlapping batches. Keep
	// the sender's order when the batch contains updates for the same occurrence.
	ordered := slices.Clone(alerts)
	slices.SortStableFunc(ordered, func(a, b intake.Alert) int {
		if a.Fingerprint != b.Fingerprint {
			return strings.Compare(a.Fingerprint, b.Fingerprint)
		}
		return a.StartsAt.Compare(b.StartsAt)
	})
	return ordered
}

func (s *Store) SaveAlerts(ctx context.Context, scope routing.Scope, alerts []intake.Alert) error {
	received := intake.ReceivedAt(ctx)
	timer := time.NewTimer(time.Second)
	defer timer.Stop()
	select {
	case s.writers <- struct{}{}:
		defer func() { <-s.writers }()
	case <-timer.C:
		metrics.Refused.Add(1)
		return errors.New("alert writers busy")
	case <-ctx.Done():
		return ctx.Err()
	}
	if len(alerts) == 0 {
		return nil
	}
	route := s.events[scope]
	if route == nil {
		// A legacy single-source configuration has no event owner. A
		// conflict still needs the membership check below, never an upsert.
		route = &event.Route{}
	}
	if s.BatchWrite && len(alerts) == 1 && alerts[0].Status == "firing" {
		if policy := route.Policies[alerts[0].Name]; policy != nil {
			return s.saveSingle(ctx, scope, route, policy, alerts[0], received)
		}
	}
	ordered := orderAlerts(alerts)
	if independentFirings(route, ordered) {
		inserted, err := s.insertIndependent(ctx, scope, ordered, received)
		if err != nil || inserted {
			return err
		}
	}
	return s.saveGrouped(ctx, scope, route, ordered, alerts, []time.Time{received})
}

func independentFirings(route *event.Route, ordered []intake.Alert) bool {
	for i, a := range ordered {
		if a.Status != "firing" || route.Policies[a.Name] != nil || i > 0 && keyFor(a) == keyFor(ordered[i-1]) {
			return false
		}
	}
	return true
}

// The independent path never updates an occurrence. If any key already
// exists, roll back the whole batch before reserving it in saveGrouped.
// A singleton conflict is a no-op. Errors (including uncertain commits)
// never fall back. Only the final committed result can update counters.
func (s *Store) insertIndependent(ctx context.Context, scope routing.Scope, ordered []intake.Alert, received time.Time) (bool, error) {
	if s.BatchWrite && len(ordered) == 1 {
		// The statement is the transaction. Exec waits for its commit.
		tag, err := s.pool.Exec(ctx, saveAlertSQL, alertArgs(scope, ordered[0])...)
		if err != nil {
			var dbErr *pgconn.PgError
			if !pgconn.SafeToRetry(err) && !errors.As(err, &dbErr) {
				metrics.UncertainCommits.Add(1)
			}
			return false, fmt.Errorf("persist alert: %w", err)
		}
		if tag.RowsAffected() != 1 {
			return false, nil
		}
	} else {
		tx, err := s.pool.Begin(ctx)
		if err != nil {
			return false, err
		}
		defer tx.Rollback(ctx)
		if s.BatchWrite {
			tag, err := tx.Exec(ctx, saveBatchSQL, batchArgs(scope, ordered)...)
			if err != nil || tag.RowsAffected() != int64(len(ordered)) {
				return false, err
			}
		} else {
			for _, a := range ordered {
				tag, err := tx.Exec(ctx, saveAlertSQL, alertArgs(scope, a)...)
				if err != nil || tag.RowsAffected() != 1 {
					return false, err
				}
			}
		}
		if err := tx.Commit(ctx); err != nil {
			if !errors.Is(err, pgx.ErrTxCommitRollback) {
				metrics.UncertainCommits.Add(1)
			}
			return false, err
		}
	}
	delta := map[string]intake.Counts{}
	for _, a := range ordered {
		c := delta[a.Name]
		c.Firing++
		c.NewInstances++
		c.NewJobs++
		delta[a.Name] = c
	}
	s.committed(scope, received, delta, uint64(len(ordered)))
	return true, nil
}

func (s *Store) committed(scope routing.Scope, received time.Time, deltas map[string]intake.Counts, created uint64) {
	for _, c := range deltas {
		metrics.NewInstances.Add(uint64(c.NewInstances))
		metrics.NewMembers.Add(uint64(c.NewMembers))
		metrics.NewEvents.Add(uint64(c.NewEvents))
		metrics.FiringJobs.Add(uint64(c.NewJobs))
	}
	metrics.NewJobs.Add(created)
	if created != 0 && s.Wake != nil {
		s.Wake(scope, created)
	}
	if s.AfterCommit != nil && len(deltas) > 0 {
		s.AfterCommit(scope, received, deltas)
	}
}

const alertPageSize = 20

func (s *Store) ListAlerts(ctx context.Context, scope routing.Scope, filter intake.Filter) (intake.Page, error) {
	rows, err := db.New(s.pool).ListAlerts(ctx, db.ListAlertsParams{
		Source: scope.Source, Service: scope.Service, Environment: scope.Environment,
		Status: filter.Status, Dispatch: filter.Dispatch, Rule: filter.Rule,
		CursorID: filter.After, IncidentID: filter.Incident, PageSize: alertPageSize + 1,
	})
	if err != nil {
		return intake.Page{}, err
	}

	page := intake.Page{Items: make([]intake.Record, 0, alertPageSize)}
	for _, row := range rows {
		if len(page.Items) == alertPageSize {
			page.Next = &page.Items[alertPageSize-1].ID
			break
		}
		page.Items = append(page.Items, alertRecord(row))
	}
	return page, nil
}

func alertRecord(row db.ListAlertsRow) intake.Record {
	record := intake.Record{
		ID: row.ID, Name: row.Name, Fingerprint: row.Fingerprint, Version: row.Version,
		Severity: row.Severity, Status: row.Status, ReceivedAt: row.ReceivedAt.UTC(),
		StartsAt: timestamp(row.StartsAt, row.StartsAtNS),
		EndsAt:   optionalTimestamp(row.EndsAt, row.EndsAtNS),
		Dispatch: row.Dispatch, Attempts: int(row.Attempts), LastError: row.LastError,
		EventID: uuidText(row.EventID), TicketReason: row.TicketReason, ActiveCount: row.ActiveCount,
	}
	// 派发 ID 只有在工单服务确认交付之后才能作为工单链接。
	if row.Dispatch == "completed" {
		record.IncidentID = uuidText(row.JobID)
	}
	// 策略缺失时，查询用空字符串和 0 占位，接口保留原有的空值。
	if row.TicketMode != "" {
		record.TicketMode = new(row.TicketMode)
	}
	if row.Minimum > 0 {
		record.Minimum = new(int(row.Minimum))
	}
	return record
}

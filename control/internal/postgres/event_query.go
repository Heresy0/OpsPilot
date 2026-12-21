package postgres

import (
	"context"
	"time"

	"github.com/jackc/pgx/v5"

	"opspilot/control/internal/event"
	"opspilot/control/internal/routing"
)

func (s *Store) ReadEvents(ctx context.Context, c routing.Route, id, op string, q event.Query) (any, error) {
	tx, err := s.pool.BeginTx(ctx, pgx.TxOptions{IsoLevel: pgx.RepeatableRead, AccessMode: pgx.ReadOnly})
	if err != nil {
		return nil, err
	}
	defer tx.Rollback(ctx)
	if op == "list" {
		return listEvents(ctx, tx, c, q)
	}
	d, err := detailFor(ctx, tx, c, id)
	if err != nil {
		return nil, err
	}
	switch op {
	case "snapshot":
		return snapshotFor(ctx, tx, c, d, q)
	case "alerts":
		return listMembers(ctx, tx, d, q)
	case "timeline":
		return listTimeline(ctx, tx, d, q)
	default:
		return d, nil
	}
}

type eventSummary struct {
	ID             string     `json:"event_id"`
	Service        string     `json:"service"`
	Environment    string     `json:"environment"`
	Version        string     `json:"service_version"`
	Policy         string     `json:"policy"`
	PolicyRevision int        `json:"policy_revision"`
	Revision       int64      `json:"revision"`
	Status         string     `json:"status"`
	Severity       string     `json:"severity"`
	Peak           string     `json:"peak_severity"`
	Active         int        `json:"active_count"`
	Total          int        `json:"total_count"`
	Opened         time.Time  `json:"opened_at"`
	Deadline       time.Time  `json:"accept_until"`
	Sealed         *time.Time `json:"sealed_at"`
	SealReason     *string    `json:"seal_reason"`
	Resolved       *time.Time `json:"resolved_at"`
	Updated        time.Time  `json:"updated_at"`
	Dispatch       string     `json:"dispatch"`
	JobID          *string    `json:"job_id"`
	IncidentID     *string    `json:"incident_id"`
	BusinessStatus *string    `json:"business_status"`
	TicketReason   *string    `json:"ticket_reason"`
	LastError      *string    `json:"last_error,omitempty"`
}

type eventDetail struct {
	eventSummary
	Observed       time.Time    `json:"observed_at"`
	Snapshot       event.Policy `json:"policy_snapshot"`
	Primary        string       `json:"primary_alert_id"`
	Trigger        *string      `json:"trigger_alert_id"`
	TicketRevision *int64       `json:"event_revision"`
}

type eventMember struct {
	ID          string     `json:"alert_id"`
	EventID     string     `json:"event_id"`
	Name        string     `json:"alertname"`
	Fingerprint string     `json:"fingerprint"`
	Starts      time.Time  `json:"starts_at"`
	Severity    string     `json:"severity"`
	Status      string     `json:"status"`
	Ends        *time.Time `json:"ends_at"`
	Joined      time.Time  `json:"joined_at"`
	Reason      string     `json:"join_reason"`
}

type eventEntry struct {
	Seq      int64     `json:"seq"`
	EventID  string    `json:"event_id"`
	Revision int64     `json:"revision"`
	Action   string    `json:"action"`
	Alert    *string   `json:"alert_id"`
	Job      *string   `json:"job_id"`
	Actor    *string   `json:"actor"`
	Reason   string    `json:"reason"`
	Occurred time.Time `json:"occurred_at"`
	Received time.Time `json:"received_at"`
}

type eventPage[T any, K any] struct {
	Items []T `json:"items"`
	Next  *K  `json:"next"`
}

func pageOf[T any, K any](items []T, key func(T) K) eventPage[T, K] {
	if items == nil {
		items = []T{}
	}
	p := eventPage[T, K]{Items: items}
	if len(items) > alertPageSize {
		last := key(items[alertPageSize-1])
		p.Next = &last
		p.Items = items[:alertPageSize]
	}
	return p
}

const eventScopeSQL = ` e.tenant_id=$1 AND e.owner_id=$2 AND e.source=$3 AND e.service=$4 AND e.environment=$5 `

func eventArgs(c routing.Route, rest ...any) []any {
	return append([]any{c.Tenant, c.Owner, c.Scope.Source, c.Scope.Service, c.Scope.Environment}, rest...)
}

const summarySQL = `SELECT e.id::text,e.service,e.environment,e.service_version,e.policy,e.policy_revision,e.revision,
    e.status,e.severity,e.peak_severity,e.active_count,e.total_count,e.opened_at,e.accept_until,
    e.sealed_at,e.seal_reason,e.resolved_at,e.updated_at,coalesce(j.state,'none'),j.id::text,
    CASE WHEN j.state='completed' THEN j.id::text END,j.ticket_reason,j.last_error `
const summarySource = ` FROM opspilot_control.events e
    LEFT JOIN opspilot_control.incident_jobs j ON j.event_id=e.id WHERE ` + eventScopeSQL

func (s *eventSummary) fields() []any {
	return []any{&s.ID, &s.Service, &s.Environment, &s.Version, &s.Policy, &s.PolicyRevision, &s.Revision, &s.Status,
		&s.Severity, &s.Peak, &s.Active, &s.Total, &s.Opened, &s.Deadline, &s.Sealed, &s.SealReason, &s.Resolved, &s.Updated,
		&s.Dispatch, &s.JobID, &s.IncidentID, &s.TicketReason, &s.LastError}
}

func listEvents(ctx context.Context, tx pgx.Tx, c routing.Route, q event.Query) (any, error) {
	rows, err := tx.Query(ctx, summarySQL+summarySource+`
        AND ($6='' OR e.status=$6) AND ($7='' OR e.severity=$7)
        AND ($8::timestamptz IS NULL OR e.opened_at >= $8) AND ($9::timestamptz IS NULL OR e.opened_at < $9)
        AND ($10::uuid IS NULL OR (e.opened_at,e.id)<(SELECT e.opened_at,e.id
            FROM opspilot_control.events e WHERE `+eventScopeSQL+` AND e.id=$10))
        ORDER BY e.opened_at DESC,e.id DESC LIMIT $11`, eventArgs(c, q.Status, q.Severity, q.Start, q.End, q.After, alertPageSize+1)...)
	if err != nil {
		return nil, err
	}
	items, err := pgx.CollectRows(rows, func(row pgx.CollectableRow) (eventSummary, error) {
		var rowData eventSummary
		err := row.Scan(rowData.fields()...)
		return rowData, err
	})
	return pageOf(items, func(s eventSummary) string { return s.ID }), err
}

func detailFor(ctx context.Context, tx pgx.Tx, c routing.Route, id string) (eventDetail, error) {
	var d eventDetail
	r := tx.QueryRow(ctx, summarySQL+`,statement_timestamp(),e.policy_snapshot,e.primary_alert_id::text,j.alert_id::text,j.event_revision`+
		summarySource+` AND e.id=$6`, eventArgs(c, id)...)
	err := r.Scan(append(d.fields(), &d.Observed, &d.Snapshot, &d.Primary, &d.Trigger, &d.TicketRevision)...)
	return d, err
}

const memberColumns = `m.alert_id::text,m.event_id::text,m.trigger_name,a.fingerprint,
        a.starts_at,a.starts_at_ns,a.severity,a.status,a.ends_at,a.ends_at_ns,m.joined_at,m.join_reason`

func scanMember(row pgx.CollectableRow) (eventMember, error) {
	var m eventMember
	var ns int16
	var endNS *int16
	err := row.Scan(&m.ID, &m.EventID, &m.Name, &m.Fingerprint, &m.Starts, &ns, &m.Severity, &m.Status, &m.Ends, &endNS, &m.Joined, &m.Reason)
	if err != nil {
		return m, err
	}
	m.Starts = m.Starts.UTC().Add(time.Duration(ns))
	if m.Ends != nil {
		end := m.Ends.UTC().Add(time.Duration(*endNS))
		m.Ends = &end
	}
	return m, nil
}

// All secondary reads use an event ID already scoped in the same snapshot.
func listMembers(ctx context.Context, tx pgx.Tx, d eventDetail, q event.Query) (any, error) {
	rows, err := tx.Query(ctx, `SELECT `+memberColumns+` FROM opspilot_control.event_alerts m
        JOIN opspilot_control.alerts a ON a.id=m.alert_id
        WHERE m.event_id=$1 AND ($2::uuid IS NULL OR (m.joined_at,m.alert_id)>(
            SELECT joined_at,alert_id FROM opspilot_control.event_alerts WHERE event_id=$1 AND alert_id=$2))
        ORDER BY m.joined_at,m.alert_id LIMIT $3`, d.ID, q.After, alertPageSize+1)
	if err != nil {
		return nil, err
	}
	items, err := pgx.CollectRows(rows, scanMember)
	return pageOf(items, func(m eventMember) string { return m.ID }), err
}

func listTimeline(ctx context.Context, tx pgx.Tx, d eventDetail, q event.Query) (any, error) {
	rows, err := tx.Query(ctx, `SELECT seq,event_id::text,revision,action,alert_id::text,job_id::text,
        actor,reason,occurred_at,occurred_at_ns,received_at FROM opspilot_control.event_timeline
        WHERE event_id=$1 AND seq>$2 ORDER BY seq LIMIT $3`, d.ID, q.Seq, alertPageSize+1)
	if err != nil {
		return nil, err
	}
	items, err := pgx.CollectRows(rows, func(r pgx.CollectableRow) (eventEntry, error) {
		var a eventEntry
		var ns int16
		err := r.Scan(&a.Seq, &a.EventID, &a.Revision, &a.Action, &a.Alert, &a.Job, &a.Actor, &a.Reason, &a.Occurred, &ns, &a.Received)
		a.Occurred = a.Occurred.UTC().Add(time.Duration(ns))
		return a, err
	})
	return pageOf(items, func(a eventEntry) int64 { return a.Seq }), err
}

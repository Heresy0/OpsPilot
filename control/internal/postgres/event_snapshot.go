package postgres

import (
	"context"
	"time"

	"github.com/jackc/pgx/v5"

	"opspilot/control/internal/event"
	"opspilot/control/internal/routing"
)

const snapshotSize = 20

type ruleSummary struct {
	Rule       string   `json:"rule"`
	Active     int      `json:"active_count"`
	Total      int      `json:"total_count"`
	Severities []string `json:"severities"`
}

type diagnosisSnapshot struct {
	eventDetail
	Tenant  string        `json:"tenant_id"`
	Owner   string        `json:"owner_id"`
	Source  string        `json:"source"`
	First   time.Time     `json:"first_signal_at"`
	Last    time.Time     `json:"last_signal_at"`
	Rules   []ruleSummary `json:"rule_counts"`
	Members []eventMember `json:"members"`
	Omitted int           `json:"omitted_count"`
}

// The detail, authorization inputs and selected observations are read on
// the same repeatable-read transaction. The size limit applies only to
// observations. Do not let an omitted member broaden automatic permission.
func snapshotFor(ctx context.Context, tx pgx.Tx, c routing.Route, d eventDetail, q event.Query) (any, error) {
	if d.JobID == nil || *d.JobID != q.Incident {
		return nil, pgx.ErrNoRows
	}
	if d.IncidentID == nil {
		return nil, event.ErrUnconfirmed
	}
	snap := diagnosisSnapshot{eventDetail: d, Tenant: c.Tenant, Owner: c.Owner, Source: c.Scope.Source}
	rows, err := tx.Query(ctx, `WITH members AS (
        SELECT m.trigger_name,m.trigger_severity,a.id,a.severity,a.status FROM opspilot_control.event_alerts m
        JOIN opspilot_control.alerts a ON a.id=m.alert_id WHERE m.event_id=$1
    ), levels AS (
        SELECT trigger_name,severity FROM members UNION
        SELECT trigger_name,trigger_severity FROM members UNION
        SELECT m.trigger_name,t.reason FROM members m JOIN opspilot_control.event_timeline t
            ON t.alert_id=m.id WHERE t.event_id=$1 AND t.action='severity_changed'
    ), counts AS (
        SELECT trigger_name,count(*) FILTER(WHERE status='firing') AS active,count(*) AS total
        FROM members GROUP BY trigger_name
    )
    SELECT trigger_name,active,total,array_agg(severity ORDER BY severity)
    FROM counts JOIN levels USING(trigger_name) GROUP BY trigger_name,active,total ORDER BY trigger_name`, d.ID)
	if err != nil {
		return nil, err
	}
	snap.Rules, err = pgx.CollectRows(rows, pgx.RowToStructByPos[ruleSummary])
	if err != nil {
		return nil, err
	}
	var ns, endNS int16
	err = tx.QueryRow(ctx, `WITH signals AS (
        SELECT a.starts_at,a.starts_at_ns,coalesce(a.ends_at,a.starts_at) AS latest,
            coalesce(a.ends_at_ns,a.starts_at_ns) AS latest_ns
        FROM opspilot_control.event_alerts m JOIN opspilot_control.alerts a ON a.id=m.alert_id WHERE m.event_id=$1
    )
    SELECT * FROM (SELECT starts_at,starts_at_ns FROM signals ORDER BY starts_at,starts_at_ns LIMIT 1) first_signal
    CROSS JOIN (SELECT latest,latest_ns FROM signals ORDER BY latest DESC,latest_ns DESC LIMIT 1) last_signal`, d.ID).Scan(&snap.First, &ns, &snap.Last, &endNS)
	if err != nil {
		return nil, err
	}
	snap.First = snap.First.UTC().Add(time.Duration(ns))
	snap.Last = snap.Last.UTC().Add(time.Duration(endNS))
	rows, err = tx.Query(ctx, `WITH ranked AS (
        SELECT a.id, a.id=$2 AS main, a.severity IN ('critical','high','unknown') AS urgent,
            row_number() OVER (PARTITION BY m.trigger_name ORDER BY (a.id=$2) DESC,
                (a.severity IN ('critical','high','unknown')) DESC,a.starts_at,a.starts_at_ns,a.id) AS position
        FROM opspilot_control.event_alerts m JOIN opspilot_control.alerts a ON a.id=m.alert_id WHERE m.event_id=$1
    )
    SELECT `+memberColumns+` FROM ranked r JOIN opspilot_control.alerts a ON a.id=r.id
        JOIN opspilot_control.event_alerts m ON m.alert_id=a.id AND m.event_id=$1
        ORDER BY r.main DESC,r.urgent DESC,(r.position=1) DESC,a.starts_at,a.starts_at_ns,a.id LIMIT $3`, d.ID, d.Primary, snapshotSize)
	if err != nil {
		return nil, err
	}
	snap.Members, err = pgx.CollectRows(rows, scanMember)
	snap.Omitted = d.Total - len(snap.Members)
	return snap, err
}

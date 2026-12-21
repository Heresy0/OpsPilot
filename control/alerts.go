package main

import (
	"context"
	"net/http"
	"net/url"
	"time"

	"github.com/jackc/pgx/v5/pgtype"
)

const alertPageSize = 20

type AlertFilter struct {
	Status, Dispatch, Rule string
	After                  pgtype.UUID
	Incident               pgtype.UUID
}

type AlertRecord struct {
	EventID      *string    `json:"event_id,omitempty"`
	TicketReason *string    `json:"ticket_reason,omitempty"`
	TicketMode   *string    `json:"ticket_mode,omitempty"`
	ActiveCount  *int       `json:"active_count,omitempty"`
	Minimum      *int       `json:"min_active_instances,omitempty"`
	ID           string     `json:"id"`
	Name         string     `json:"name"`
	Fingerprint  string     `json:"fingerprint"`
	Version      string     `json:"version"`
	Severity     string     `json:"severity"`
	Status       string     `json:"status"`
	StartsAt     time.Time  `json:"starts_at"`
	EndsAt       *time.Time `json:"ends_at"`
	ReceivedAt   time.Time  `json:"received_at"`
	Dispatch     string     `json:"dispatch"`
	Attempts     int        `json:"attempts"`
	LastError    *string    `json:"last_error"`
	IncidentID   *string    `json:"incident_id"`
}

type AlertPage struct {
	Items []AlertRecord `json:"items"`
	Next  *string       `json:"next"`
}

func parseAlertFilter(query url.Values) (AlertFilter, bool) {
	var filter AlertFilter
	for key, values := range query {
		if len(values) != 1 || values[0] == "" {
			return filter, false
		}
		switch key {
		case "source", "service", "environment":
			// These are checked against the configured scope by the handler.
		case "rule":
			if !scopeName.MatchString(values[0]) {
				return filter, false
			}
			filter.Rule = values[0]
		case "status":
			if values[0] != "firing" && values[0] != "resolved" {
				return filter, false
			}
			filter.Status = values[0]
		case "dispatch":
			switch values[0] {
			case "pending", "running", "completed", "failed", "none":
				filter.Dispatch = values[0]
			default:
				return filter, false
			}
		case "incident_id":
			if err := filter.Incident.Scan(values[0]); err != nil {
				return filter, false
			}
		case "after":
			if err := filter.After.Scan(values[0]); err != nil {
				return filter, false
			}
		default:
			return filter, false
		}
	}
	return filter, true
}

func listAlerts(cfg config, store intakeStore) http.HandlerFunc {
	scope := cfg.scope
	return func(w http.ResponseWriter, r *http.Request) {
		query, err := url.ParseQuery(r.URL.RawQuery)
		filter, valid := parseAlertFilter(query)
		if err != nil || !valid {
			fail(w, http.StatusUnprocessableEntity, "ALERT_QUERY_INVALID")
			return
		}
		if query.Get("source") != scope.Source || query.Get("service") != scope.Service ||
			query.Get("environment") != scope.Environment {
			fail(w, http.StatusForbidden, "ALERT_SCOPE_DENIED")
			return
		}
		if _, ok := cfg.additionalAlertNames[filter.Rule]; filter.Rule != "" && filter.Rule != cfg.alertName && !ok {
			fail(w, http.StatusForbidden, "ALERT_RULE_DENIED")
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
		defer cancel()
		page, err := store.ListAlerts(ctx, scope, filter)
		if err != nil {
			fail(w, http.StatusServiceUnavailable, "STORAGE_UNAVAILABLE")
			return
		}
		reply(w, http.StatusOK, page)
	}
}

func (s *PostgresStore) ListAlerts(ctx context.Context, scope Scope, filter AlertFilter) (AlertPage, error) {
	// Start time and ID are immutable, even if recovery arrives between pages.
	// Only a completed bridge receipt confirms a link to an existing ticket.
	rows, err := s.pool.Query(ctx, `
		SELECT a.id::text, a.name, a.fingerprint, a.version, a.severity, a.status,
		       a.starts_at, a.starts_at_ns, a.ends_at, a.ends_at_ns, a.received_at,
		       COALESCE(j.state, 'none'), COALESCE(j.attempt, 0), j.last_error,
		       CASE WHEN j.state = 'completed' THEN j.id::text END,
               e.id::text,j.ticket_reason,e.policy_snapshot->>'ticket_mode',e.active_count,
               (e.policy_snapshot->>'min_active_instances')::int
		FROM opspilot_control.alerts a
		LEFT JOIN opspilot_control.event_alerts m ON m.alert_id = a.id
        LEFT JOIN opspilot_control.events e ON e.id=m.event_id
        LEFT JOIN opspilot_control.incident_jobs j ON j.event_id=m.event_id OR (m.alert_id IS NULL AND j.alert_id=a.id)
		WHERE a.source = $1 AND a.service = $2 AND a.environment = $3
		  AND ($4 = '' OR a.status = $4)
		  AND ($5 = '' OR COALESCE(j.state, 'none') = $5)
		  AND ($8::uuid IS NULL OR j.id = $8)
		  AND ($9='' OR a.name=$9)
		  AND ($6::uuid IS NULL OR (a.starts_at, a.starts_at_ns, a.id) < (
		      SELECT starts_at, starts_at_ns, id FROM opspilot_control.alerts
		      WHERE id = $6 AND source = $1 AND service = $2 AND environment = $3
		  ))
		ORDER BY a.starts_at DESC, a.starts_at_ns DESC, a.id DESC
		LIMIT $7`, scope.Source, scope.Service, scope.Environment,
		filter.Status, filter.Dispatch, filter.After, alertPageSize+1, filter.Incident, filter.Rule)
	if err != nil {
		return AlertPage{}, err
	}
	defer rows.Close()

	page := AlertPage{Items: make([]AlertRecord, 0, alertPageSize)}
	for rows.Next() {
		if len(page.Items) == alertPageSize {
			page.Next = &page.Items[alertPageSize-1].ID
			break
		}
		var row AlertRecord
		var startNS int16
		var endNS *int16
		if err := rows.Scan(&row.ID, &row.Name, &row.Fingerprint, &row.Version, &row.Severity, &row.Status,
			&row.StartsAt, &startNS, &row.EndsAt, &endNS, &row.ReceivedAt, &row.Dispatch,
			&row.Attempts, &row.LastError, &row.IncidentID, &row.EventID, &row.TicketReason, &row.TicketMode, &row.ActiveCount, &row.Minimum); err != nil {
			return AlertPage{}, err
		}
		row.StartsAt = row.StartsAt.UTC().Add(time.Duration(startNS))
		row.ReceivedAt = row.ReceivedAt.UTC()
		if row.EndsAt != nil {
			at := row.EndsAt.UTC().Add(time.Duration(*endNS))
			row.EndsAt = &at
		}
		page.Items = append(page.Items, row)
	}
	rows.Close()
	return page, rows.Err()
}

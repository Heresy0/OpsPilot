package main

import (
	"context"
	"errors"
	"net/http"
	"net/url"
	"slices"
	"strconv"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgtype"
)

type eventQuery struct {
	status, severity, incident string
	start, end                 *time.Time
	after                      pgtype.UUID
	seq                        int64
}

func parseEventQuery(q url.Values, op string) (eventQuery, bool) {
	var f eventQuery
	for key, v := range q {
		if len(v) != 1 || v[0] == "" {
			return f, false
		}
		x := v[0]
		switch {
		case key == "source" || key == "service" || key == "environment":
		case op == "snapshot" && key == "incident_id":
			var job pgtype.UUID
			if job.Scan(x) != nil {
				return f, false
			}
			f.incident = job.String()
		case key == "after" && op == "timeline":
			n, err := strconv.ParseInt(x, 10, 64)
			if err != nil || n < 1 {
				return f, false
			}
			f.seq = n
		case key == "after" && (op == "list" || op == "alerts"):
			if f.after.Scan(x) != nil {
				return f, false
			}
		case op == "list" && key == "status" && (x == "firing" || x == "resolved"):
			f.status = x
		case op == "list" && key == "severity" && slices.Contains(levels, x):
			f.severity = x
		case op == "list" && (key == "start" || key == "end"):
			t, err := time.Parse(time.RFC3339Nano, x)
			if err != nil {
				return f, false
			}
			if key == "start" {
				f.start = &t
			} else {
				f.end = &t
			}
		default:
			return f, false
		}
	}
	return f, (op != "snapshot" || f.incident != "") && (f.start == nil || f.end == nil || f.end.After(*f.start))
}

func (s *PostgresStore) readEvents(ctx context.Context, c config, id, op string, q eventQuery) (any, error) {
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

func eventEndpoints(mux *http.ServeMux, c config, s *PostgresStore) {
	if c.tenant == "" || c.owner == "" {
		return
	}
	for op, path := range map[string]string{
		"list": "", "detail": "/{id}", "alerts": "/{id}/alerts", "timeline": "/{id}/timeline",
		"ticket": "/{id}/ticket", "seal": "/{id}/seal", "snapshot": "/{id}/snapshot",
	} {
		method, token := "GET", c.alertReadToken
		if op == "ticket" || op == "seal" {
			method, token = "POST", c.retryToken
		}
		if token == "" {
			continue
		}
		mux.HandleFunc(method+" /internal/v1/events"+path, bearer(token, func(w http.ResponseWriter, r *http.Request) {
			query, err := url.ParseQuery(r.URL.RawQuery)
			q, ok := parseEventQuery(query, op)
			id := r.PathValue("id")
			var uuid pgtype.UUID
			if err != nil || !ok || (op != "list" && uuid.Scan(id) != nil) {
				fail(w, 422, "EVENT_QUERY_INVALID")
				return
			}
			if query.Get("source") != c.scope.Source || query.Get("service") != c.scope.Service || query.Get("environment") != c.scope.Environment {
				fail(w, 403, "EVENT_SCOPE_DENIED")
				return
			}
			ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
			defer cancel()
			var data any
			status := 200
			if method == "POST" {
				var change eventChange
				if !decode(w, r, &change, 4096, true) {
					return
				}
				if change.Actor != c.owner {
					fail(w, 403, "EVENT_SCOPE_DENIED")
					return
				}
				if !validText(change.Reason, 240) || !scopeName.MatchString(change.Key) || change.Revision < 1 || op == "ticket" && change.Misgrouped {
					fail(w, 422, "EVENT_REQUEST_INVALID")
					return
				}
				var result eventResult
				result, err = s.mutateEvent(ctx, c, id, op, change)
				if result.Created && !result.Replayed {
					status = 202
				}
				data = result
			} else {
				data, err = s.readEvents(ctx, c, id, op, q)
			}
			switch {
			case errors.Is(err, pgx.ErrNoRows):
				fail(w, 404, "EVENT_NOT_FOUND")
			case errors.Is(err, errUnconfirmed):
				fail(w, 409, "DELIVERY_NOT_CONFIRMED")
			case errors.Is(err, errEventConflict):
				fail(w, 409, "EVENT_REVISION_CONFLICT")
			case err != nil:
				fail(w, 503, "EVENT_UPSTREAM_UNAVAILABLE")
			default:
				reply(w, status, data)
			}
		}))
	}
}

type eventChange struct {
	Actor      string `json:"actor"`
	Reason     string `json:"reason"`
	Key        string `json:"request_key"`
	Revision   int64  `json:"expected_revision"`
	Misgrouped bool   `json:"misgrouped,omitempty"`
}
type eventResult struct {
	ID       string  `json:"event_id"`
	Revision int64   `json:"revision"`
	Job      *string `json:"job_id"`
	Created  bool    `json:"created"`
	Replayed bool    `json:"replayed"`
}

var errEventConflict = errors.New("event revision or request content conflict")

func (s *PostgresStore) mutateEvent(ctx context.Context, c config, id, op string, a eventChange) (eventResult, error) {
	var result eventResult
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return result, err
	}
	defer tx.Rollback(ctx)
	e, err := readEvent(tx.QueryRow(ctx, "SELECT "+eventColumns+" FROM opspilot_control.events e WHERE "+
		eventScopeSQL+" AND e.id=$6 FOR UPDATE OF e", eventArgs(c, id)...))
	if err != nil {
		return result, err
	}
	result.ID = e.id
	action := "ticket_requested"
	if op == "seal" {
		action = "sealed"
		if a.Misgrouped {
			action = "misgrouped"
		}
	}
	// The scope and identity have already been checked. A successful operation
	// increments exactly once, so the stored revision also binds its precondition.
	var prior, reason string
	err = tx.QueryRow(ctx, `SELECT action,reason,revision,job_id::text FROM opspilot_control.event_timeline
        WHERE event_id=$1 AND actor=$2 AND request_key=$3 AND (action='ticket_requested')=$4`,
		e.id, a.Actor, a.Key, op == "ticket").Scan(&prior, &reason, &result.Revision, &result.Job)
	if err == nil {
		if action != prior || reason != a.Reason || result.Revision-1 != a.Revision {
			return result, errEventConflict
		}
		result.Replayed = true
		return result, nil
	}
	if !errors.Is(err, pgx.ErrNoRows) {
		return result, err
	}
	if a.Revision != e.revision {
		return result, errEventConflict
	}
	b := eventBatch{scope: c.scope}
	if err = tx.QueryRow(ctx, `SELECT clock_timestamp(),(SELECT id::text FROM opspilot_control.incident_jobs WHERE event_id=$1)`, e.id).Scan(&b.now, &result.Job); err != nil {
		return result, err
	}
	e.revision++
	result.Revision = e.revision
	if op == "ticket" && result.Job == nil {
		e.ticketed = false
		job := b.ticket(e, e.primary, "manual")
		result.Job = &job
		result.Created = true
	}
	if op == "seal" && e.sealed == nil {
		e.sealed = &b.now
		e.seal = "manual"
		if a.Misgrouped {
			e.seal = "misgrouped"
		}
	}
	b.persist(e)
	b.sql.Queue(`INSERT INTO opspilot_control.event_timeline
        (event_id,revision,action,job_id,actor,reason,request_key,occurred_at,received_at)
        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$8)`, e.id, e.revision, action, result.Job, a.Actor, a.Reason, a.Key, b.now)
	return result, b.commit(ctx, s, tx, b.now)
}

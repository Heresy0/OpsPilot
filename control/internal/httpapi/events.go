package httpapi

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

	"opspilot/control/internal/event"
	"opspilot/control/internal/routing"
)

func parseEventQuery(q url.Values, op string) (event.Query, bool) {
	var f event.Query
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
			f.Incident = job.String()
		case key == "after" && op == "timeline":
			n, err := strconv.ParseInt(x, 10, 64)
			if err != nil || n < 1 {
				return f, false
			}
			f.Seq = n
		case key == "after" && (op == "list" || op == "alerts"):
			if f.After.Scan(x) != nil {
				return f, false
			}
		case op == "list" && key == "status" && (x == "firing" || x == "resolved"):
			f.Status = x
		case op == "list" && key == "severity" && slices.Contains(event.Levels, x):
			f.Severity = x
		case op == "list" && (key == "start" || key == "end"):
			t, err := time.Parse(time.RFC3339Nano, x)
			if err != nil {
				return f, false
			}
			if key == "start" {
				f.Start = &t
			} else {
				f.End = &t
			}
		default:
			return f, false
		}
	}
	return f, (op != "snapshot" || f.Incident != "") && (f.Start == nil || f.End == nil || f.End.After(*f.Start))
}

func eventEndpoints(mux *http.ServeMux, c routing.Route, s Store) {
	if c.Tenant == "" || c.Owner == "" {
		return
	}
	for op, path := range map[string]string{
		"list": "", "detail": "/{id}", "alerts": "/{id}/alerts", "timeline": "/{id}/timeline",
		"ticket": "/{id}/ticket", "seal": "/{id}/seal", "snapshot": "/{id}/snapshot",
	} {
		method, token := "GET", c.AlertReadToken
		if op == "ticket" || op == "seal" {
			method, token = "POST", c.RetryToken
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
			if query.Get("source") != c.Scope.Source || query.Get("service") != c.Scope.Service || query.Get("environment") != c.Scope.Environment {
				fail(w, 403, "EVENT_SCOPE_DENIED")
				return
			}
			ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
			defer cancel()
			var data any
			status := 200
			if method == "POST" {
				var change event.Change
				if !decode(w, r, &change, 4096, true) {
					return
				}
				if change.Actor != c.Owner {
					fail(w, 403, "EVENT_SCOPE_DENIED")
					return
				}
				if !routing.ValidText(change.Reason, 240) || !routing.ValidName(change.Key) || change.Revision < 1 || op == "ticket" && change.Misgrouped {
					fail(w, 422, "EVENT_REQUEST_INVALID")
					return
				}
				var result event.Result
				result, err = s.MutateEvent(ctx, c, id, op, change)
				if result.Created && !result.Replayed {
					status = 202
				}
				data = result
			} else {
				data, err = s.ReadEvents(ctx, c, id, op, q)
			}
			switch {
			case errors.Is(err, pgx.ErrNoRows):
				fail(w, 404, "EVENT_NOT_FOUND")
			case errors.Is(err, event.ErrUnconfirmed):
				fail(w, 409, "DELIVERY_NOT_CONFIRMED")
			case errors.Is(err, event.ErrConflict):
				fail(w, 409, "EVENT_REVISION_CONFLICT")
			case err != nil:
				fail(w, 503, "EVENT_UPSTREAM_UNAVAILABLE")
			default:
				reply(w, status, data)
			}
		}))
	}
}

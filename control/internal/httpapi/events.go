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
	var filter event.Query
	for key, values := range q {
		if len(values) != 1 || values[0] == "" {
			return filter, false
		}
		value := values[0]
		switch {
		case key == "source" || key == "service" || key == "environment":
		case op == "snapshot" && key == "incident_id":
			var job pgtype.UUID
			if job.Scan(value) != nil {
				return filter, false
			}
			filter.Incident = job.String()
		case key == "after" && op == "timeline":
			n, err := strconv.ParseInt(value, 10, 64)
			if err != nil || n < 1 {
				return filter, false
			}
			filter.Seq = n
		case key == "after" && (op == "list" || op == "alerts"):
			if filter.After.Scan(value) != nil {
				return filter, false
			}
		case op == "list" && key == "status" && (value == "firing" || value == "resolved"):
			filter.Status = value
		case op == "list" && key == "severity" && slices.Contains(event.Levels, value):
			filter.Severity = value
		case op == "list" && (key == "start" || key == "end"):
			t, err := time.Parse(time.RFC3339Nano, value)
			if err != nil {
				return filter, false
			}
			if key == "start" {
				filter.Start = &t
			} else {
				filter.End = &t
			}
		default:
			return filter, false
		}
	}
	hasRequiredIncident := op != "snapshot" || filter.Incident != ""
	validWindow := filter.Start == nil || filter.End == nil || filter.End.After(*filter.Start)
	return filter, hasRequiredIncident && validWindow
}

func eventEndpoints(mux *http.ServeMux, route routing.Route, store Store) {
	if route.Tenant == "" || route.Owner == "" {
		return
	}
	for op, path := range map[string]string{
		"list": "", "detail": "/{id}", "alerts": "/{id}/alerts", "timeline": "/{id}/timeline",
		"ticket": "/{id}/ticket", "seal": "/{id}/seal", "snapshot": "/{id}/snapshot",
	} {
		method, token := "GET", route.AlertReadToken
		if op == "ticket" || op == "seal" {
			method, token = "POST", route.RetryToken
		}
		if token == "" {
			continue
		}
		mux.HandleFunc(method+" /internal/v1/events"+path, bearer(token, func(w http.ResponseWriter, r *http.Request) {
			query, err := url.ParseQuery(r.URL.RawQuery)
			filter, ok := parseEventQuery(query, op)
			id := r.PathValue("id")
			var uuid pgtype.UUID
			if err != nil || !ok || (op != "list" && uuid.Scan(id) != nil) {
				fail(w, http.StatusUnprocessableEntity, "EVENT_QUERY_INVALID")
				return
			}
			if !matchesScope(query, route.Scope) {
				fail(w, http.StatusForbidden, "EVENT_SCOPE_DENIED")
				return
			}
			ctx, cancel := context.WithTimeout(r.Context(), storeTimeout)
			defer cancel()
			var data any
			status := http.StatusOK
			if method == "POST" {
				var change event.Change
				if !decode(w, r, &change, maxEventChangeBytes, true) {
					return
				}
				if change.Actor != route.Owner {
					fail(w, http.StatusForbidden, "EVENT_SCOPE_DENIED")
					return
				}
				if !routing.ValidText(change.Reason, maxReasonLength) || !routing.ValidName(change.Key) ||
					change.Revision < 1 || (op == "ticket" && change.Misgrouped) {
					fail(w, http.StatusUnprocessableEntity, "EVENT_REQUEST_INVALID")
					return
				}
				var result event.Result
				result, err = store.MutateEvent(ctx, route, id, op, change)
				if result.Created && !result.Replayed {
					status = http.StatusAccepted
				}
				data = result
			} else {
				data, err = store.ReadEvents(ctx, route, id, op, filter)
			}
			switch {
			case errors.Is(err, pgx.ErrNoRows):
				fail(w, http.StatusNotFound, "EVENT_NOT_FOUND")
			case errors.Is(err, event.ErrUnconfirmed):
				fail(w, http.StatusConflict, "DELIVERY_NOT_CONFIRMED")
			case errors.Is(err, event.ErrConflict):
				fail(w, http.StatusConflict, "EVENT_REVISION_CONFLICT")
			case err != nil:
				fail(w, http.StatusServiceUnavailable, "EVENT_UPSTREAM_UNAVAILABLE")
			default:
				reply(w, status, data)
			}
		}))
	}
}

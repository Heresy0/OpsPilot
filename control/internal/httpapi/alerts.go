package httpapi

import (
	"context"
	"net/http"
	"net/url"
	"time"

	"opspilot/control/internal/intake"
	"opspilot/control/internal/routing"
)

func parseAlertFilter(query url.Values) (intake.Filter, bool) {
	var filter intake.Filter
	for key, values := range query {
		if len(values) != 1 || values[0] == "" {
			return filter, false
		}
		switch key {
		case "source", "service", "environment":
			// These are checked against the configured scope by the handler.
		case "rule":
			if !routing.ValidName(values[0]) {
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

func listAlerts(cfg routing.Route, store Store) http.HandlerFunc {
	scope := cfg.Scope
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
		if _, ok := cfg.AdditionalAlertNames[filter.Rule]; filter.Rule != "" && filter.Rule != cfg.AlertName && !ok {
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

package httpapi

import (
	"net/http"
	"net/url"

	"opspilot/control/internal/metrics"
	"opspilot/control/internal/routing"
)

func hotspotHandler(scope routing.Scope, h HotspotReader) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		q, err := url.ParseQuery(r.URL.RawQuery)
		if err != nil || len(q) != 3 || len(q["source"]) != 1 || len(q["service"]) != 1 || len(q["environment"]) != 1 {
			fail(w, http.StatusUnprocessableEntity, "HOTSPOT_QUERY_INVALID")
			return
		}
		if !matchesScope(q, scope) {
			fail(w, http.StatusForbidden, "ALERT_SCOPE_DENIED")
			return
		}
		metrics.HotspotQueries.Add(1)
		reply(w, http.StatusOK, h.Describe(r.Context(), scope))
	}
}

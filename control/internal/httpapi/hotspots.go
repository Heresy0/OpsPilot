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
			fail(w, 422, "HOTSPOT_QUERY_INVALID")
			return
		}
		if q.Get("source") != scope.Source || q.Get("service") != scope.Service || q.Get("environment") != scope.Environment {
			fail(w, 403, "ALERT_SCOPE_DENIED")
			return
		}
		metrics.HotspotQueries.Add(1)
		reply(w, 200, h.Describe(r.Context(), scope))
	}
}

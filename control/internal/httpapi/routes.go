package httpapi

import (
	"context"
	"crypto/sha256"
	"net/http"
	"strings"
	"time"

	"opspilot/control/internal/hotspot"
	"opspilot/control/internal/metrics"
	"opspilot/control/internal/routing"
)

func New(routes []routing.Route, s Store, heat HotspotReader) http.Handler {
	if heat == nil {
		heat = (*hotspot.Tracker)(nil)
	}
	handlers := map[[32]byte]http.Handler{}
	first := api(routes[0], s, heat)
	for _, c := range routes {
		h := api(c, s, heat)
		for _, token := range []string{c.AlertToken, c.DeployToken, c.ReadToken, c.AlertReadToken, c.RetryToken} {
			if token != "" {
				handlers[sha256.Sum256([]byte(token))] = h
			}
		}
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/healthz" || r.URL.Path == "/readyz" {
			first.ServeHTTP(w, r)
			return
		}
		h := first
		if len(routes) > 1 {
			fields := strings.Fields(r.Header.Get("Authorization"))
			if len(fields) != 2 || handlers[sha256.Sum256([]byte(fields[1]))] == nil {
				fail(w, 401, "SOURCE_UNAUTHORIZED")
				return
			}
			h = handlers[sha256.Sum256([]byte(fields[1]))]
		}
		h.ServeHTTP(w, r)
	})
}

func retryHandler(c routing.Route, store Store) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		var body struct{ Actor, Reason string }
		if !decode(w, r, &body, 2048, true) {
			return
		}
		if !routing.ValidName(body.Actor) || (c.Owner != "" && body.Actor != c.Owner) || !routing.ValidText(body.Reason, 240) {
			fail(w, 422, "INVALID_RETRY")
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
		defer cancel()
		queued, err := store.Retry(ctx, c.Scope, r.PathValue("id"), body.Actor, body.Reason)
		if err != nil {
			fail(w, 503, "STORAGE_UNAVAILABLE")
			return
		}
		if !queued {
			fail(w, 409, "NOT_FAILED")
			return
		}
		reply(w, 202, map[string]bool{"queued": true})
	}
}

func controlMetrics(s Store, heat HotspotReader) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), 3*time.Second)
		defer cancel()
		db, err := s.Metrics(ctx)
		if err != nil {
			fail(w, 503, "STORAGE_UNAVAILABLE")
			return
		}
		w.Header().Set("Content-Type", "text/plain; version=0.0.4")
		metrics.Render(w, db, heat.Health())
	}
}

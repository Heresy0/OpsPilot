package httpapi

import (
	"context"
	"crypto/sha256"
	"net/http"
	"strings"

	"opspilot/control/internal/hotspot"
	"opspilot/control/internal/metrics"
	"opspilot/control/internal/routing"
)

func New(routes []routing.Route, store Store, heat HotspotReader) http.Handler {
	// 关闭热点时仍提供 Health 和 Describe，Tracker 的空指针接收者返回禁用状态。
	if heat == nil {
		heat = (*hotspot.Tracker)(nil)
	}
	first := api(routes[0], store, heat)
	if len(routes) == 1 {
		return first
	}

	handlers := map[[sha256.Size]byte]http.Handler{}
	for i, route := range routes {
		handler := first
		if i > 0 {
			handler = api(route, store, heat)
		}
		tokens := []string{
			route.AlertToken, route.DeployToken, route.ReadToken,
			route.AlertReadToken, route.RetryToken,
		}
		for _, token := range tokens {
			if token != "" {
				handlers[sha256.Sum256([]byte(token))] = handler
			}
		}
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/healthz" || r.URL.Path == "/readyz" {
			first.ServeHTTP(w, r)
			return
		}
		// 令牌先定位服务，具体接口的 bearer 仍会校验权限。
		fields := strings.Fields(r.Header.Get("Authorization"))
		if len(fields) != 2 {
			fail(w, http.StatusUnauthorized, "SOURCE_UNAUTHORIZED")
			return
		}
		handler := handlers[sha256.Sum256([]byte(fields[1]))]
		if handler == nil {
			fail(w, http.StatusUnauthorized, "SOURCE_UNAUTHORIZED")
			return
		}
		handler.ServeHTTP(w, r)
	})
}

func retryHandler(route routing.Route, store Store) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		var body struct{ Actor, Reason string }
		if !decode(w, r, &body, maxRetryBytes, true) {
			return
		}
		if !routing.ValidName(body.Actor) || (route.Owner != "" && body.Actor != route.Owner) || !routing.ValidText(body.Reason, maxReasonLength) {
			fail(w, http.StatusUnprocessableEntity, "INVALID_RETRY")
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), storeTimeout)
		defer cancel()
		queued, err := store.Retry(ctx, route.Scope, r.PathValue("id"), body.Actor, body.Reason)
		if err != nil {
			fail(w, http.StatusServiceUnavailable, "STORAGE_UNAVAILABLE")
			return
		}
		if !queued {
			fail(w, http.StatusConflict, "NOT_FAILED")
			return
		}
		reply(w, http.StatusAccepted, map[string]bool{"queued": true})
	}
}

func controlMetrics(s Store, heat HotspotReader) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), metricsTimeout)
		defer cancel()
		db, err := s.Metrics(ctx)
		if err != nil {
			fail(w, http.StatusServiceUnavailable, "STORAGE_UNAVAILABLE")
			return
		}
		w.Header().Set("Content-Type", "text/plain; version=0.0.4")
		metrics.Render(w, db, heat.Health())
	}
}

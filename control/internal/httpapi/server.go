// Package httpapi 负责接收器的 HTTP 路由、鉴权和请求校验。
package httpapi

import (
	"context"
	"errors"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"time"

	"opspilot/control/internal/event"
	"opspilot/control/internal/hotspot"
	"opspilot/control/internal/intake"
	"opspilot/control/internal/metrics"
	"opspilot/control/internal/routing"
)

const (
	storeTimeout        = 5 * time.Second
	readinessTimeout    = 2 * time.Second
	metricsTimeout      = 3 * time.Second
	maxAlertBodyBytes   = 1 << 20
	maxDeploymentBytes  = 8 << 10
	maxEventChangeBytes = 4 << 10
	maxRetryBytes       = 2 << 10
	maxReasonLength     = 240
	maxDeploymentWindow = 24 * time.Hour
)

var releaseID = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}$`)

// Store describes the operations available to the authenticated HTTP handlers.
type Store interface {
	Retry(context.Context, routing.Scope, string, string, string) (bool, error)
	ReadEvents(context.Context, routing.Route, string, string, event.Query) (any, error)
	MutateEvent(context.Context, routing.Route, string, string, event.Change) (event.Result, error)
	Metrics(context.Context) (metrics.Database, error)
	Ready(context.Context) error
	SaveAlerts(context.Context, routing.Scope, []intake.Alert) error
	ListAlerts(context.Context, routing.Scope, intake.Filter) (intake.Page, error)
	PutDeployment(context.Context, string, intake.Deployment) error
	ListDeployments(context.Context, string, string, string, time.Time, time.Time) ([]intake.Deployment, error)
}

type alertDelivery struct {
	Alerts []struct {
		Status      string            `json:"status"`
		Labels      map[string]string `json:"labels"`
		Fingerprint string            `json:"fingerprint"`
		StartsAt    time.Time         `json:"startsAt"`
		EndsAt      time.Time         `json:"endsAt"`
	} `json:"alerts"`
	TruncatedAlerts int `json:"truncatedAlerts"`
}

type HotspotReader interface {
	Health() string
	Describe(context.Context, routing.Scope) hotspot.Summary
}

func api(cfg routing.Route, store Store, heat HotspotReader) http.Handler {
	mux := http.NewServeMux()
	if cfg.RetryToken != "" {
		mux.HandleFunc("POST /internal/v1/alerts/{id}/retry", bearer(cfg.RetryToken, retryHandler(cfg, store)))
	}
	eventEndpoints(mux, cfg, store)
	mux.HandleFunc("GET /metrics", bearer(cfg.AlertReadToken, controlMetrics(store, heat)))
	if cfg.AlertReadToken != "" {
		mux.HandleFunc("GET /internal/v1/alerts", bearer(cfg.AlertReadToken, listAlerts(cfg, store)))
		mux.HandleFunc("GET /internal/v1/alert-hotspots", bearer(cfg.AlertReadToken, hotspotHandler(cfg.Scope, heat)))
	}
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) {
		reply(w, http.StatusOK, map[string]string{"status": "ok", "hotspots": heat.Health()})
	})
	mux.HandleFunc("GET /readyz", func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), readinessTimeout)
		defer cancel()
		if err := store.Ready(ctx); err != nil {
			fail(w, http.StatusServiceUnavailable, "STORAGE_UNAVAILABLE")
			return
		}
		reply(w, http.StatusOK, map[string]string{"status": "ready", "hotspots": heat.Health()})
	})
	mux.HandleFunc("POST /api/v1/webhooks/alertmanager", bearer(cfg.AlertToken, func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		metrics.ReceivedBatches.Add(1)
		committed := false
		defer func() {
			metrics.IntakeLatency.Observe(time.Since(start))
			if !committed {
				metrics.FailedBatches.Add(1)
			}
		}()
		var delivery alertDelivery
		if !decode(w, r, &delivery, maxAlertBodyBytes, false) {
			return
		}
		if delivery.Alerts == nil || delivery.TruncatedAlerts < 0 {
			fail(w, http.StatusUnprocessableEntity, "ALERT_DELIVERY_INVALID")
			return
		}
		alerts := make([]intake.Alert, 0, len(delivery.Alerts))
		metrics.ObserveBatch(len(delivery.Alerts))
		metrics.TruncatedEntries.Add(uint64(delivery.TruncatedAlerts))
		// 一次 Webhook 可以包含多条告警。先逐条匹配路由，整批校验通过后才调用 SaveAlerts。
		for _, entry := range delivery.Alerts {
			if !cfg.MatchesAlert(entry.Labels) {
				continue
			}
			if !routing.ValidName(entry.Fingerprint) || !validTimestamp(entry.StartsAt) ||
				(entry.Status != "firing" && entry.Status != "resolved") {
				fail(w, http.StatusUnprocessableEntity, "ALERT_INVALID")
				return
			}
			alert := intake.Alert{
				Fingerprint: entry.Fingerprint, Name: entry.Labels["alertname"], Status: entry.Status,
				Severity: severity(entry.Labels["severity"]), StartsAt: entry.StartsAt.UTC(),
			}
			if entry.Status == "resolved" {
				if !validTimestamp(entry.EndsAt) || entry.EndsAt.Before(entry.StartsAt) {
					fail(w, http.StatusUnprocessableEntity, "ALERT_END_INVALID")
					return
				}
				end := entry.EndsAt.UTC()
				alert.EndsAt = &end
			}
			alerts = append(alerts, alert)
		}
		ctx, cancel := context.WithTimeout(r.Context(), storeTimeout)
		defer cancel()
		ctx = intake.WithReceivedAt(ctx, start)
		if err := store.SaveAlerts(ctx, cfg.Scope, alerts); err != nil {
			if errors.Is(ctx.Err(), context.DeadlineExceeded) {
				metrics.IntakeTimeouts.Add(1)
			}
			fail(w, http.StatusServiceUnavailable, "STORAGE_UNAVAILABLE")
			return
		}
		committed = true
		// accepted 包含重复投递的匹配条目。去重和归组后，实际新增的工单可能更少。
		metrics.Accepted.Add(uint64(len(alerts)))
		metrics.Ignored.Add(uint64(len(delivery.Alerts) - len(alerts)))
		reply(w, http.StatusAccepted, map[string]int{
			"accepted": len(alerts), "ignored": len(delivery.Alerts) - len(alerts), "truncated": delivery.TruncatedAlerts,
		})
	}))
	mux.HandleFunc("POST /api/v1/webhooks/deployments", bearer(cfg.DeployToken, func(w http.ResponseWriter, r *http.Request) {
		var deployment intake.Deployment
		if !decode(w, r, &deployment, maxDeploymentBytes, true) {
			return
		}
		if deployment.Service != cfg.Scope.Service || deployment.Environment != cfg.Scope.Environment {
			fail(w, http.StatusForbidden, "DEPLOYMENT_SCOPE_DENIED")
			return
		}
		link, err := url.Parse(deployment.URL)
		validURL := err == nil && link.Scheme == "https" && link.Hostname() != "" && link.User == nil &&
			!link.ForceQuery && link.RawQuery == "" && !strings.Contains(deployment.URL, "#")
		if !releaseID.MatchString(deployment.ID) || !routing.ValidText(deployment.Version, 40) ||
			!validTimestamp(deployment.OccurredAt) || !routing.ValidText(deployment.URL, 512) || !validURL {
			fail(w, http.StatusUnprocessableEntity, "DEPLOYMENT_INVALID")
			return
		}
		deployment.OccurredAt = deployment.OccurredAt.UTC()
		ctx, cancel := context.WithTimeout(r.Context(), storeTimeout)
		defer cancel()
		err = store.PutDeployment(ctx, cfg.Scope.Source, deployment)
		if errors.Is(err, intake.ErrDeploymentConflict) {
			fail(w, http.StatusConflict, "DEPLOYMENT_ID_REUSED")
			return
		}
		if err != nil {
			fail(w, http.StatusServiceUnavailable, "STORAGE_UNAVAILABLE")
			return
		}
		reply(w, http.StatusAccepted, map[string]string{"deployment_id": deployment.ID})
	}))
	mux.HandleFunc("GET /internal/v1/deployments", bearer(cfg.ReadToken, func(w http.ResponseWriter, r *http.Request) {
		query, err := url.ParseQuery(r.URL.RawQuery)
		if err != nil || len(query) != 4 || len(query["service"]) != 1 || len(query["environment"]) != 1 ||
			len(query["start"]) != 1 || len(query["end"]) != 1 {
			fail(w, http.StatusUnprocessableEntity, "DEPLOYMENT_QUERY_INVALID")
			return
		}
		if query.Get("service") != cfg.Scope.Service || query.Get("environment") != cfg.Scope.Environment {
			fail(w, http.StatusForbidden, "DEPLOYMENT_SCOPE_DENIED")
			return
		}
		start, firstErr := time.Parse(time.RFC3339Nano, query.Get("start"))
		end, secondErr := time.Parse(time.RFC3339Nano, query.Get("end"))
		if firstErr != nil || secondErr != nil || start.Year() < 1970 || end.Year() > 9998 ||
			!end.After(start) || end.Sub(start) > maxDeploymentWindow {
			fail(w, http.StatusUnprocessableEntity, "DEPLOYMENT_WINDOW_INVALID")
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), storeTimeout)
		defer cancel()
		items, err := store.ListDeployments(ctx, cfg.Scope.Source, cfg.Scope.Service, cfg.Scope.Environment, start, end)
		if err != nil {
			fail(w, http.StatusServiceUnavailable, "STORAGE_UNAVAILABLE")
			return
		}
		if items == nil {
			items = []intake.Deployment{}
		}
		reply(w, http.StatusOK, map[string][]intake.Deployment{"items": items})
	}))
	return mux
}

func validTimestamp(value time.Time) bool {
	return value.Year() >= 1970 && value.Year() <= 9998
}

func severity(label string) string {
	switch strings.ToLower(label) {
	case "critical", "page":
		return "critical"
	case "high", "error":
		return "high"
	case "medium", "warning", "warn":
		return "medium"
	case "low", "info":
		return "low"
	default:
		return "unknown"
	}
}

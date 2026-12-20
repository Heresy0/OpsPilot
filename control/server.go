package main

import (
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

type Scope struct {
	Source, Service, Environment, Version string
}

type Alert struct {
	Fingerprint, Name, Status, Severity string
	StartsAt                            time.Time
	EndsAt                              *time.Time
}

type Deployment struct {
	ID          string    `json:"deployment_id"`
	Service     string    `json:"service"`
	Environment string    `json:"environment"`
	Version     string    `json:"version"`
	URL         string    `json:"url"`
	OccurredAt  time.Time `json:"occurred_at"`
}

type Job struct {
	eventReference
	ID, LeaseToken string
	Alert          Alert
	Scope          Scope
	Attempt        int
	Wait           time.Duration
}

type intakeStore interface {
	Ready(context.Context) error
	SaveAlerts(context.Context, Scope, []Alert) error
	ListAlerts(context.Context, Scope, AlertFilter) (AlertPage, error)
	PutDeployment(context.Context, string, Deployment) error
	ListDeployments(context.Context, string, string, string, time.Time, time.Time) ([]Deployment, error)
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

func api(cfg config, store intakeStore) http.Handler {
	mux := http.NewServeMux()
	var heat *hotspots
	if cfg.retryToken != "" {
		mux.HandleFunc("POST /internal/v1/alerts/{id}/retry", bearer(cfg.retryToken, retryHandler(cfg, store)))
	}
	if db, ok := store.(*PostgresStore); ok {
		eventEndpoints(mux, cfg, db)
		heat = db.heat
		mux.HandleFunc("GET /metrics", bearer(cfg.alertReadToken, controlMetrics(db)))
	}
	if cfg.alertReadToken != "" {
		mux.HandleFunc("GET /internal/v1/alerts", bearer(cfg.alertReadToken, listAlerts(cfg, store)))
		mux.HandleFunc("GET /internal/v1/alert-hotspots", bearer(cfg.alertReadToken, hotspotHandler(cfg.scope, heat)))
	}
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) {
		reply(w, http.StatusOK, map[string]string{"status": "ok", "hotspots": heat.health()})
	})
	mux.HandleFunc("GET /readyz", func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
		defer cancel()
		if err := store.Ready(ctx); err != nil {
			fail(w, http.StatusServiceUnavailable, "STORAGE_UNAVAILABLE")
			return
		}
		reply(w, http.StatusOK, map[string]string{"status": "ready", "hotspots": heat.health()})
	})
	mux.HandleFunc("POST /api/v1/webhooks/alertmanager", bearer(cfg.alertToken, func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		receivedBatches.Add(1)
		committed := false
		defer func() {
			intakeLatency.observe(time.Since(start))
			if !committed {
				failedBatches.Add(1)
			}
		}()
		var delivery alertDelivery
		if !decode(w, r, &delivery, 1<<20, false) {
			return
		}
		if delivery.Alerts == nil || delivery.TruncatedAlerts < 0 {
			fail(w, http.StatusUnprocessableEntity, "ALERT_DELIVERY_INVALID")
			return
		}
		alerts := make([]Alert, 0, len(delivery.Alerts))
		observeBatch(len(delivery.Alerts))
		truncatedEntries.Add(uint64(delivery.TruncatedAlerts))
		for _, entry := range delivery.Alerts {
			if !cfg.matchesAlert(entry.Labels) {
				continue
			}
			if !scopeName.MatchString(entry.Fingerprint) || !validTimestamp(entry.StartsAt) ||
				(entry.Status != "firing" && entry.Status != "resolved") {
				fail(w, http.StatusUnprocessableEntity, "ALERT_INVALID")
				return
			}
			alert := Alert{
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
		ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
		defer cancel()
		ctx = context.WithValue(ctx, receivedAtKey{}, start)
		if err := store.SaveAlerts(ctx, cfg.scope, alerts); err != nil {
			if errors.Is(ctx.Err(), context.DeadlineExceeded) {
				intakeTimeouts.Add(1)
			}
			fail(w, http.StatusServiceUnavailable, "STORAGE_UNAVAILABLE")
			return
		}
		committed = true
		accepted.Add(uint64(len(alerts)))
		ignored.Add(uint64(len(delivery.Alerts) - len(alerts)))
		reply(w, http.StatusAccepted, map[string]int{
			"accepted": len(alerts), "ignored": len(delivery.Alerts) - len(alerts), "truncated": delivery.TruncatedAlerts,
		})
	}))
	mux.HandleFunc("POST /api/v1/webhooks/deployments", bearer(cfg.deployToken, func(w http.ResponseWriter, r *http.Request) {
		var deployment Deployment
		if !decode(w, r, &deployment, 8<<10, true) {
			return
		}
		if deployment.Service != cfg.scope.Service || deployment.Environment != cfg.scope.Environment {
			fail(w, http.StatusForbidden, "DEPLOYMENT_SCOPE_DENIED")
			return
		}
		link, err := url.Parse(deployment.URL)
		if !releaseID.MatchString(deployment.ID) || !validText(deployment.Version, 40) ||
			!validTimestamp(deployment.OccurredAt) || !validText(deployment.URL, 512) ||
			err != nil || link.Scheme != "https" || link.Hostname() == "" || link.User != nil ||
			link.ForceQuery || link.RawQuery != "" || strings.Contains(deployment.URL, "#") {
			fail(w, http.StatusUnprocessableEntity, "DEPLOYMENT_INVALID")
			return
		}
		deployment.OccurredAt = deployment.OccurredAt.UTC()
		ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
		defer cancel()
		err = store.PutDeployment(ctx, cfg.scope.Source, deployment)
		if errors.Is(err, ErrDeploymentConflict) {
			fail(w, http.StatusConflict, "DEPLOYMENT_ID_REUSED")
			return
		}
		if err != nil {
			fail(w, http.StatusServiceUnavailable, "STORAGE_UNAVAILABLE")
			return
		}
		reply(w, http.StatusAccepted, map[string]string{"deployment_id": deployment.ID})
	}))
	mux.HandleFunc("GET /internal/v1/deployments", bearer(cfg.readToken, func(w http.ResponseWriter, r *http.Request) {
		query, err := url.ParseQuery(r.URL.RawQuery)
		if err != nil || len(query) != 4 || len(query["service"]) != 1 || len(query["environment"]) != 1 ||
			len(query["start"]) != 1 || len(query["end"]) != 1 {
			fail(w, http.StatusUnprocessableEntity, "DEPLOYMENT_QUERY_INVALID")
			return
		}
		if query.Get("service") != cfg.scope.Service || query.Get("environment") != cfg.scope.Environment {
			fail(w, http.StatusForbidden, "DEPLOYMENT_SCOPE_DENIED")
			return
		}
		start, firstErr := time.Parse(time.RFC3339Nano, query.Get("start"))
		end, secondErr := time.Parse(time.RFC3339Nano, query.Get("end"))
		if firstErr != nil || secondErr != nil || start.Year() < 1970 || end.Year() > 9998 ||
			!end.After(start) || end.Sub(start) > 24*time.Hour {
			fail(w, http.StatusUnprocessableEntity, "DEPLOYMENT_WINDOW_INVALID")
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
		defer cancel()
		items, err := store.ListDeployments(ctx, cfg.scope.Source, cfg.scope.Service, cfg.scope.Environment, start, end)
		if err != nil {
			fail(w, http.StatusServiceUnavailable, "STORAGE_UNAVAILABLE")
			return
		}
		if items == nil {
			items = []Deployment{}
		}
		reply(w, http.StatusOK, map[string][]Deployment{"items": items})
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

func bearer(expected string, next http.HandlerFunc) http.HandlerFunc {
	digest := sha256.Sum256([]byte(expected))
	return func(w http.ResponseWriter, r *http.Request) {
		fields := strings.Fields(r.Header.Get("Authorization"))
		if expected != "" && len(fields) == 2 && strings.EqualFold(fields[0], "Bearer") {
			provided := sha256.Sum256([]byte(fields[1]))
			if subtle.ConstantTimeCompare(provided[:], digest[:]) == 1 {
				next(w, r)
				return
			}
		}
		w.Header().Set("WWW-Authenticate", "Bearer")
		fail(w, http.StatusUnauthorized, "SOURCE_UNAUTHORIZED")
	}
}

func decode(w http.ResponseWriter, r *http.Request, target any, limit int64, strict bool) bool {
	r.Body = http.MaxBytesReader(w, r.Body, limit)
	decoder := json.NewDecoder(r.Body)
	if strict {
		decoder.DisallowUnknownFields()
	}
	err := decoder.Decode(target)
	if err == nil {
		err = decoder.Decode(new(json.RawMessage))
		if err == io.EOF {
			return true
		}
	}
	var tooLarge *http.MaxBytesError
	if errors.As(err, &tooLarge) {
		fail(w, http.StatusRequestEntityTooLarge, "BODY_TOO_LARGE")
	} else {
		fail(w, http.StatusBadRequest, "INVALID_JSON")
	}
	return false
}

func fail(w http.ResponseWriter, status int, code string) {
	reply(w, status, map[string]string{"error": code})
}

func reply(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}

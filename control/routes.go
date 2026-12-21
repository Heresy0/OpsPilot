package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"regexp"
	"strings"
	"sync/atomic"
	"time"
)

type rule struct {
	Source           string   `json:"source"`
	Tenant           string   `json:"tenant_id"`
	Owner            string   `json:"owner"`
	Service          string   `json:"service"`
	Environment      string   `json:"environment"`
	Version          string   `json:"version"`
	PreviousVersions []string `json:"previous_versions"`
	Prefix           string   `json:"prefix"`
	Rules            []string `json:"rules"`
	LabelService     string   `json:"label_service"`
	LabelEnvironment string   `json:"label_environment"`
	Jobs             []string `json:"jobs"`
}

var prefixPattern = regexp.MustCompile("^[A-Z][A-Z0-9_]{0,39}_$")

func loadRoutes() ([]config, error) {
	path := os.Getenv("OPSPILOT_ROUTES_FILE")
	if path == "" {
		c, e := loadConfig()
		return []config{c}, e
	}
	f, e := os.Open(path)
	if e != nil {
		return nil, e
	}
	defer f.Close()
	var doc struct {
		Routes []rule `json:"routes"`
	}
	d := json.NewDecoder(f)
	d.DisallowUnknownFields()
	if d.Decode(&doc) != nil || d.Decode(new(any)) != io.EOF || len(doc.Routes) == 0 || len(doc.Routes) > 64 {
		return nil, errors.New("invalid routes document")
	}
	var routes []config
	seen := map[string]bool{}
	for i, r := range doc.Routes {
		if !prefixPattern.MatchString(r.Prefix) || !scopeName.MatchString(r.Tenant) || !scopeName.MatchString(r.Owner) || len(r.Rules) == 0 {
			return nil, fmt.Errorf("invalid route %d", i)
		}
		for _, name := range r.Rules {
			if !scopeName.MatchString(name) {
				return nil, fmt.Errorf("invalid rule on route %d", i)
			}
		}
		for _, job := range r.Jobs {
			if strings.Contains(job, ",") || !validText(job, 80) {
				return nil, errors.New("invalid job label")
			}
		}
		fields := map[string]string{"SOURCE_ID": r.Source, "SERVICE": r.Service, "ENVIRONMENT": r.Environment, "SERVICE_VERSION": r.Version,
			"ALERT_LABEL_SERVICE": r.LabelService, "ALERT_LABEL_ENVIRONMENT": r.LabelEnvironment, "ALERT_NAME": r.Rules[0],
			"ADDITIONAL_ALERT_NAMES": strings.Join(r.Rules[1:], ","), "ALERT_LABEL_JOBS": strings.Join(r.Jobs, ",")}
		c, err := parseConfig(func(key string) string {
			name := strings.TrimPrefix(key, "OPSPILOT_")
			if val, ok := fields[name]; ok {
				return val
			}
			if strings.HasSuffix(name, "_TOKEN") {
				return os.Getenv(r.Prefix + name)
			}
			return os.Getenv(key)
		})
		if err != nil {
			return nil, fmt.Errorf("route %d: %w", i, err)
		}
		if c.alertReadToken == "" {
			return nil, errors.New("route requires alert read token")
		}
		c.tenant, c.owner = r.Tenant, r.Owner
		for _, k := range []string{"scope:" + r.Source + "/" + r.Service + "/" + r.Environment, "binding:" + r.Tenant + "/" + r.Service + "/" + r.Environment,
			"token:" + c.bridgeToken, "token:" + c.alertToken, "token:" + c.deployToken, "token:" + c.readToken, "token:" + c.alertReadToken, "token:" + c.retryToken} {
			if k == "token:" {
				continue
			}
			if seen[k] {
				return nil, fmt.Errorf("ambiguous scope or shared credential at route %d", i)
			}
			seen[k] = true
		}
		routes = append(routes, c)
	}
	return routes, nil
}

// Pin the delivery identity across restarts, including jobs not yet claimed.
func (s *PostgresStore) bindRoutes(ctx context.Context, routes []config) error {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return err
	}
	defer tx.Rollback(ctx)
	for _, r := range routes {
		if r.owner == "" {
			continue
		}
		tag, err := tx.Exec(ctx, `INSERT INTO opspilot_control.route_owners AS old(source,service,environment,tenant_id,owner_id)
    VALUES($1,$2,$3,$4,$5) ON CONFLICT(source,service,environment) DO UPDATE SET owner_id=old.owner_id
    WHERE old.owner_id=excluded.owner_id AND old.tenant_id=excluded.tenant_id`, r.scope.Source, r.scope.Service, r.scope.Environment, r.tenant, r.owner)
		if err != nil {
			return err
		}
		if tag.RowsAffected() != 1 {
			return errors.New("route owner changed; use a new source")
		}
	}
	return tx.Commit(ctx)
}

var accepted, ignored, rejected, deliveries atomic.Uint64

func routedAPI(routes []config, s *PostgresStore) http.Handler {
	handlers := map[[32]byte]http.Handler{}
	first := api(routes[0], s)
	for _, c := range routes {
		h := api(c, s)
		for _, token := range []string{c.alertToken, c.deployToken, c.readToken, c.alertReadToken, c.retryToken} {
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

func retryHandler(c config, store intakeStore) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		var body struct{ Actor, Reason string }
		if !decode(w, r, &body, 2048, true) {
			return
		}
		if !scopeName.MatchString(body.Actor) || (c.owner != "" && body.Actor != c.owner) || !validText(body.Reason, 240) {
			fail(w, 422, "INVALID_RETRY")
			return
		}
		db, ok := store.(*PostgresStore)
		if !ok {
			fail(w, 503, "STORAGE_UNAVAILABLE")
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
		defer cancel()
		tag, err := db.pool.Exec(ctx, `WITH retried AS (
            UPDATE opspilot_control.incident_jobs j SET state='pending',available_at=now(),updated_at=now()
            FROM opspilot_control.alerts a LEFT JOIN opspilot_control.event_alerts m ON m.alert_id=a.id
            WHERE a.id::text=$1 AND a.source=$2 AND a.service=$3 AND a.environment=$4 AND j.state='failed'
              AND (j.event_id=m.event_id OR (m.alert_id IS NULL AND j.alert_id=a.id))
            RETURNING j.id,j.event_id,j.last_error,j.attempt
        ), changed AS (
            UPDATE opspilot_control.events e SET revision=e.revision+1,updated_at=clock_timestamp()
            FROM retried r WHERE e.id=r.event_id RETURNING e.id,e.revision,e.updated_at,r.id AS job_id
        ), logged AS (
            INSERT INTO opspilot_control.event_timeline(event_id,revision,action,job_id,actor,reason,occurred_at,received_at)
            SELECT id,revision,'ticket_retried',job_id,$5,$6,updated_at,updated_at FROM changed
        )
        INSERT INTO opspilot_control.retry_audit(job_id,actor,reason,previous_error,attempt)
        SELECT id,$5,$6,last_error,attempt FROM retried`, r.PathValue("id"), c.scope.Source, c.scope.Service, c.scope.Environment, body.Actor, body.Reason)
		if err != nil {
			fail(w, 503, "STORAGE_UNAVAILABLE")
			return
		}
		if tag.RowsAffected() != 1 {
			fail(w, 409, "NOT_FAILED")
			return
		}
		if db.wake != nil {
			db.wake(c.scope, 1)
		}
		reply(w, 202, map[string]bool{"queued": true})
	}
}

func controlMetrics(s *PostgresStore) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		var age float64
		var depth, failed int64
		var lockWait int
		ctx, cancel := context.WithTimeout(r.Context(), 3*time.Second)
		defer cancel()
		err := s.pool.QueryRow(ctx, `SELECT
            greatest(0,extract(epoch FROM now()-min(created_at) FILTER(WHERE state!='failed'))),
            count(*) FILTER(WHERE state!='failed'),count(*) FILTER(WHERE state='failed'),
            (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND wait_event_type='Lock')
            FROM opspilot_control.incident_jobs WHERE state IN ('pending','running','failed')`).Scan(&age, &depth, &failed, &lockWait)
		if err != nil {
			fail(w, 503, "STORAGE_UNAVAILABLE")
			return
		}
		w.Header().Set("Content-Type", "text/plain; version=0.0.4")
		fmt.Fprintf(w, "opspilot_db_waiting_locks %d\n", lockWait)
		fmt.Fprintf(w, "opspilot_oldest_dispatch_seconds %.3f\nopspilot_dispatch_depth %d\nopspilot_dispatch_failed %d\n", age, depth, failed)
		renderMetrics(w, s)
	}
}

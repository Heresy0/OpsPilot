package main

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"time"
)

type ruleCount struct {
	Rule string `json:"rule"`
	counts
}

type window struct {
	end     int64
	epoch   uint64
	at      time.Time
	total   counts
	rules   []ruleCount
	quality string
}

type summary struct {
	Source      string      `json:"source"`
	Service     string      `json:"service"`
	Environment string      `json:"environment"`
	Version     string      `json:"version"`
	Mode        string      `json:"mode"`
	Quality     string      `json:"quality"`
	State       string      `json:"state"`
	Quota       string      `json:"quota"`
	Backlog     int64       `json:"backlog"`
	Start       time.Time   `json:"window_start"`
	End         time.Time   `json:"window_end"`
	Sampled     time.Time   `json:"sampled_at"`
	Total       counts      `json:"total"`
	Rules       []ruleCount `json:"rules"`
}

func (r *routeHeat) cachedWindow(end int64, epoch uint64) (window, bool) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if w := r.cached; w != nil && w.epoch == epoch && w.end == end && time.Since(w.at) < time.Second {
		return *w, true
	}
	return window{}, false
}

func (h *hotspots) loadWindow(ctx context.Context, r *routeHeat, end int64) (window, error) {
	h.mu.Lock()
	epoch, offline, clean := h.epoch, h.offline, h.cleanSince
	h.mu.Unlock()
	if offline {
		return window{}, errors.New("statistics unavailable")
	}
	if w, ok := r.cachedWindow(end, epoch); ok {
		return w, nil
	}
	// There are no user-controlled filters on the summary. Scope, owners,
	// version and the full rule whitelist are part of the server-built prefix.
	key := fmt.Sprintf("%s:%d:%d", r.prefix, end, epoch)
	result := h.group.DoChan(key, func() (any, error) {
		if w, ok := r.cachedWindow(end, epoch); ok {
			return w, nil
		}
		query, cancel := context.WithTimeout(context.Background(), 450*time.Millisecond)
		defer cancel()
		hotspotReads.Add(1)
		perRule, complete, err := h.stats.read(query, r.prefix, r.rules, end)
		if err != nil {
			h.failed(time.Now())
			return nil, errors.New("statistics unavailable")
		}
		// Keep the monotonic component until serializing the response.
		w := window{end: end, epoch: epoch, at: time.Now(), quality: "complete"}
		if end-windowSeconds < clean {
			w.quality = "warming"
		} else if !complete {
			w.quality = "incomplete"
		}
		for _, name := range r.rules {
			c := perRule[name]
			w.total = w.total.plus(c)
			if c.Firing+c.Resolved > 0 {
				w.rules = append(w.rules, ruleCount{Rule: name, counts: c})
			}
		}
		slices.SortFunc(w.rules, func(a, b ruleCount) int {
			if a.Firing != b.Firing {
				if a.Firing > b.Firing {
					return -1
				}
				return 1
			}
			return strings.Compare(a.Rule, b.Rule)
		})
		h.mu.Lock()
		valid := h.epoch == epoch && !h.offline
		h.mu.Unlock()
		if !valid {
			return nil, errors.New("statistics changed")
		}
		r.mu.Lock()
		if r.cached == nil || r.cached.end <= w.end {
			r.cached = &w
		}
		r.mu.Unlock()
		return w, nil
	})
	select {
	case <-ctx.Done():
		return window{}, ctx.Err()
	case got := <-result:
		if got.Err != nil {
			return window{}, got.Err
		}
		return got.Val.(window), nil
	}
}

func (h *hotspots) describe(ctx context.Context, scope Scope) summary {
	now := time.Now().UTC()
	end := windowEnd(now)
	s := summary{Source: scope.Source, Service: scope.Service, Environment: scope.Environment, Version: scope.Version,
		Mode: "off", Quality: "disabled", State: "UNKNOWN", Quota: "off",
		Start: time.Unix(end-windowSeconds, 0).UTC(), End: time.Unix(end, 0).UTC(), Sampled: now, Rules: []ruleCount{}}
	if h == nil {
		return s
	}
	s.Mode, s.Quality, s.Quota = h.cfg.mode, "degraded", "local"
	r := h.routes[scope]
	if r == nil {
		return s
	}
	w, err := h.loadWindow(ctx, r, end)
	if err != nil {
		return s
	}
	s.Sampled, s.Quality, s.Total = w.at.UTC(), w.quality, w.total
	if w.rules != nil {
		s.Rules = w.rules
	}
	p := h.current(r, now)
	s.Backlog = p.depth
	if s.Quality == "complete" {
		if p.level == "UNKNOWN" || p.end != end {
			s.Quality = "incomplete"
		} else {
			s.State, s.Quota = p.level, "normal"
			if p.tight {
				s.Quota = "storm"
			}
		}
	}
	return s
}

func (h *hotspots) health() string {
	if h == nil {
		return "disabled"
	}
	if !h.available() {
		return "degraded"
	}
	for _, r := range h.routes {
		if h.current(r, time.Now()).level == "UNKNOWN" {
			return "warming"
		}
	}
	return "ready"
}

func hotspotHandler(scope Scope, h *hotspots) http.HandlerFunc {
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
		hotspotQueries.Add(1)
		reply(w, 200, h.describe(r.Context(), scope))
	}
}

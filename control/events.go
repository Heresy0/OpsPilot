package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"slices"
	"time"
)

type eventPolicy struct {
	Name     string   `json:"policy"`
	Revision int      `json:"revision"`
	Rules    []string `json:"rules"`
	Window   int      `json:"window_seconds"`
	Mode     string   `json:"ticket_mode"`
	Minimum  int      `json:"min_active_instances,omitempty"`
	Expiry   string   `json:"on_expiry,omitempty"`
}

type eventRoute struct {
	tenant, owner string
	policies      map[string]*eventPolicy
}
type eventConfig map[Scope]*eventRoute

// Credentials, version and ownership always come from the registered route.
func readPolicies(r io.Reader, routes []config) (eventConfig, error) {
	var file struct {
		Routes []struct {
			Source      string        `json:"source"`
			Service     string        `json:"service"`
			Environment string        `json:"environment"`
			Policies    []eventPolicy `json:"policies"`
		} `json:"routes"`
	}
	d := json.NewDecoder(r)
	d.DisallowUnknownFields()
	if d.Decode(&file) != nil || d.Decode(new(any)) != io.EOF || len(file.Routes) == 0 {
		return nil, errors.New("invalid event rules file")
	}
	result := eventConfig{}
	for i, row := range file.Routes {
		n := slices.IndexFunc(routes, func(c config) bool {
			return c.scope.Source == row.Source && c.scope.Service == row.Service && c.scope.Environment == row.Environment && c.owner != "" && c.tenant != ""
		})
		if n < 0 || len(row.Policies) == 0 || result[routes[n].scope] != nil {
			return nil, fmt.Errorf("unknown, duplicate or empty event route %d", i)
		}
		c := routes[n]
		route := &eventRoute{c.tenant, c.owner, map[string]*eventPolicy{}}
		names := map[string]bool{}
		for j := range row.Policies {
			p := &row.Policies[j]
			if !scopeName.MatchString(p.Name) || names[p.Name] || p.Revision < 1 || p.Revision > 2147483647 || len(p.Rules) == 0 || len(p.Rules) > maxRules ||
				p.Window < 30 || p.Window > 900 || !p.validMode() {
				return nil, fmt.Errorf("invalid policy %d for event route %d", j, i)
			}
			names[p.Name] = true
			slices.Sort(p.Rules)
			for _, rule := range p.Rules {
				_, known := c.additionalAlertNames[rule]
				if (!known && rule != c.alertName) || route.policies[rule] != nil {
					return nil, fmt.Errorf("unregistered or duplicate rule on event route %d", i)
				}
				route.policies[rule] = p
			}
		}
		result[c.scope] = route
	}
	return result, nil
}

func (p eventPolicy) matches(other eventPolicy) bool {
	return p.Name == other.Name && p.Revision == other.Revision && p.Window == other.Window && p.Mode == other.Mode && p.Minimum == other.Minimum && p.Expiry == other.Expiry && slices.Equal(p.Rules, other.Rules)
}

func (p eventPolicy) validMode() bool {
	switch p.Mode {
	case "threshold":
		return p.Minimum >= 2 && p.Minimum <= 100 && p.Expiry == "ticket_if_active"
	case "record_only", "immediate":
		return p.Minimum == 0 && p.Expiry == ""
	}
	return false
}

func loadEvents(routes []config) (eventConfig, error) {
	switch os.Getenv("OPSPILOT_EVENT_MODE") {
	case "", "off":
		return eventConfig{}, nil
	case "active":
		f, err := os.Open(os.Getenv("OPSPILOT_EVENT_RULES_FILE"))
		if err != nil {
			return nil, errors.New("active event mode requires a readable OPSPILOT_EVENT_RULES_FILE")
		}
		defer f.Close()
		return readPolicies(f, routes)
	default:
		return nil, errors.New("OPSPILOT_EVENT_MODE must be off or active")
	}
}

func (p eventPolicy) ticket(severity string, active int, expired bool) string {
	if active == 0 {
		return ""
	}
	if expired {
		if p.Mode == "threshold" {
			return "expiry"
		}
		return ""
	}
	switch severity {
	case "critical", "high", "unknown":
		return severity
	}
	if p.Mode == "immediate" || p.Mode == "threshold" && active >= p.Minimum {
		return p.Mode
	}
	return ""
}

func (p eventPolicy) accepts(t, first, last time.Time) bool {
	window := time.Duration(p.Window) * time.Second
	return last.Sub(t) <= window && t.Sub(first) <= window
}

// Reject configuration changes that silently reuse an existing policy revision.
// On rollback only the admission of NEW members stops. Historical associations
// continue to receive updates and active threshold groups keep their deadline.
func (s *PostgresStore) configureEvents(ctx context.Context, routes []config, policies eventConfig) error {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return err
	}
	defer tx.Rollback(ctx)
	if _, err = tx.Exec(ctx, "SELECT pg_advisory_xact_lock(2043579234,2)"); err != nil {
		return err
	}
	s.events = eventConfig{}
	for _, c := range routes {
		scope := c.scope
		route := policies[scope]
		var history bool
		err = tx.QueryRow(ctx, `SELECT EXISTS(SELECT FROM opspilot_control.events WHERE source=$1 AND service=$2 AND environment=$3)`, scope.Source, scope.Service, scope.Environment).Scan(&history)
		if err != nil {
			return err
		}
		if !history && route == nil {
			continue
		}
		if c.owner == "" || c.tenant == "" {
			return errors.New("historical events require a registered owner")
		}
		if route == nil {
			route = &eventRoute{c.tenant, c.owner, nil}
		}
		s.events[scope] = route
		current := map[string]int{}
		for _, p := range route.policies {
			if current[p.Name] != 0 {
				continue
			}
			var conflict bool
			err = tx.QueryRow(ctx, `SELECT EXISTS(SELECT FROM opspilot_control.events
                WHERE source=$1 AND service=$2 AND environment=$3 AND policy=$4
                AND (policy_revision>$5 OR (policy_revision=$5 AND policy_snapshot<>$6::jsonb)))`,
				scope.Source, scope.Service, scope.Environment, p.Name, p.Revision, p).Scan(&conflict)
			if err != nil {
				return err
			}
			if conflict {
				return fmt.Errorf("event policy %s requires a new revision", p.Name)
			}
			current[p.Name] = p.Revision
		}
		_, err = tx.Exec(ctx, `WITH retired AS (
           UPDATE opspilot_control.events SET sealed_at=now(),seal_reason='policy_disabled',updated_at=now(),revision=revision+1
           WHERE source=$1 AND service=$2 AND environment=$3 AND sealed_at IS NULL
             AND (service_version<>$4 OR ($5::jsonb->>policy)::int IS DISTINCT FROM policy_revision)
           RETURNING id,revision)
           INSERT INTO opspilot_control.event_timeline(event_id,revision,action,reason,occurred_at)
           SELECT id,revision,'sealed','policy_disabled',now() FROM retired`, scope.Source, scope.Service, scope.Environment, scope.Version, current)
		if err != nil {
			return err
		}
	}
	return tx.Commit(ctx)
}

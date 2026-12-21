// Package event 根据服务登记、告警级别和时间窗决定是否归组和建单。
package event

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"slices"
	"time"

	"opspilot/control/internal/routing"
)

type Policy struct {
	Name     string   `json:"policy"`
	Revision int      `json:"revision"`
	Rules    []string `json:"rules"`
	Window   int      `json:"window_seconds"`
	Mode     string   `json:"ticket_mode"`
	Minimum  int      `json:"min_active_instances,omitempty"`
	Expiry   string   `json:"on_expiry,omitempty"`
}

type Route struct {
	Tenant, Owner string
	Policies      map[string]*Policy
}

type Config map[routing.Scope]*Route

// Credentials, version and ownership always come from the registered route.
func ReadPolicies(r io.Reader, routes []routing.Route) (Config, error) {
	var file struct {
		Routes []struct {
			Source      string   `json:"source"`
			Service     string   `json:"service"`
			Environment string   `json:"environment"`
			Policies    []Policy `json:"policies"`
		} `json:"routes"`
	}
	d := json.NewDecoder(r)
	d.DisallowUnknownFields()
	if d.Decode(&file) != nil || d.Decode(new(any)) != io.EOF || len(file.Routes) == 0 {
		return nil, errors.New("invalid event rules file")
	}
	result := Config{}
	for i, row := range file.Routes {
		n := slices.IndexFunc(routes, func(c routing.Route) bool {
			return c.Scope.Source == row.Source && c.Scope.Service == row.Service && c.Scope.Environment == row.Environment && c.Owner != "" && c.Tenant != ""
		})
		if n < 0 || len(row.Policies) == 0 || result[routes[n].Scope] != nil {
			return nil, fmt.Errorf("unknown, duplicate or empty event route %d", i)
		}
		c := routes[n]
		route := &Route{c.Tenant, c.Owner, map[string]*Policy{}}
		names := map[string]bool{}
		for j := range row.Policies {
			p := &row.Policies[j]
			if !routing.ValidName(p.Name) || names[p.Name] || p.Revision < 1 || p.Revision > 2147483647 || len(p.Rules) == 0 || len(p.Rules) > routing.MaxRules ||
				p.Window < 30 || p.Window > 900 || !p.validMode() {
				return nil, fmt.Errorf("invalid policy %d for event route %d", j, i)
			}
			names[p.Name] = true
			slices.Sort(p.Rules)
			for _, rule := range p.Rules {
				_, known := c.AdditionalAlertNames[rule]
				if (!known && rule != c.AlertName) || route.Policies[rule] != nil {
					return nil, fmt.Errorf("unregistered or duplicate rule on event route %d", i)
				}
				route.Policies[rule] = p
			}
		}
		result[c.Scope] = route
	}
	return result, nil
}

func (p Policy) Matches(other Policy) bool {
	return p.Name == other.Name && p.Revision == other.Revision && p.Window == other.Window && p.Mode == other.Mode && p.Minimum == other.Minimum && p.Expiry == other.Expiry && slices.Equal(p.Rules, other.Rules)
}

func (p Policy) validMode() bool {
	switch p.Mode {
	case "threshold":
		return p.Minimum >= 2 && p.Minimum <= 100 && p.Expiry == "ticket_if_active"
	case "record_only", "immediate":
		return p.Minimum == 0 && p.Expiry == ""
	}
	return false
}

func Load(routes []routing.Route) (Config, error) {
	switch os.Getenv("OPSPILOT_EVENT_MODE") {
	case "", "off":
		return Config{}, nil
	case "active":
		f, err := os.Open(os.Getenv("OPSPILOT_EVENT_RULES_FILE"))
		if err != nil {
			return nil, errors.New("active event mode requires a readable OPSPILOT_EVENT_RULES_FILE")
		}
		defer f.Close()
		return ReadPolicies(f, routes)
	default:
		return nil, errors.New("OPSPILOT_EVENT_MODE must be off or active")
	}
}

func (p Policy) Ticket(severity string, active int, expired bool) string {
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

func (p Policy) Accepts(t, first, last time.Time) bool {
	window := time.Duration(p.Window) * time.Second
	return last.Sub(t) <= window && t.Sub(first) <= window
}

package hotspot

import (
	"errors"
	"fmt"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"

	"opspilot/control/internal/routing"
)

type Config struct {
	mode, namespace              string
	rate, storm, burst, fallback int
	options                      *redis.Options
}

func ParseConfig(get func(string) string, routes []routing.Route) (Config, error) {
	c := Config{mode: get("OPSPILOT_HOTSPOT_MODE"), namespace: get("OPSPILOT_REDIS_NAMESPACE"),
		rate: 120, storm: 40, burst: 12, fallback: 20}
	if c.mode == "" || c.mode == "off" {
		c.mode = "off"
		return c, nil
	}
	if c.mode != "observe" && c.mode != "enforce" {
		return c, errors.New("invalid OPSPILOT_HOTSPOT_MODE")
	}
	if !routing.ValidName(c.namespace) {
		return c, errors.New("enable hotspots with an explicit OPSPILOT_REDIS_NAMESPACE")
	}
	raw := get("OPSPILOT_REDIS_URL")
	address, invalid := url.Parse(raw)
	opts, err := redis.ParseURL(raw)
	if invalid != nil || address.Hostname() == "" || err != nil || (address.Scheme != "redis" && address.Scheme != "rediss") ||
		strings.ContainsAny(raw, "?#") || len(raw) > 2048 || opts.DB < 0 {
		return c, errors.New("invalid OPSPILOT_REDIS_URL")
	}
	// A timeout after an increment or a grant is ambiguous. Never replay it.
	opts.MaxRetries = -1
	opts.DialerRetries = 1
	opts.DialTimeout = 120 * time.Millisecond
	opts.ReadTimeout = 150 * time.Millisecond
	opts.WriteTimeout = 150 * time.Millisecond
	opts.PoolTimeout = 100 * time.Millisecond
	opts.PoolSize = 12
	opts.MaxActiveConns = 16
	opts.ContextTimeoutEnabled = true
	opts.DisableIdentity = true
	opts.Protocol = 2
	c.options = opts
	for name, dst := range map[string]*int{
		"OPSPILOT_DISPATCH_RATE": &c.rate, "OPSPILOT_DISPATCH_STORM_RATE": &c.storm,
		"OPSPILOT_DISPATCH_BURST": &c.burst, "OPSPILOT_DISPATCH_LOCAL_RATE": &c.fallback,
	} {
		if raw := get(name); raw != "" {
			*dst, err = strconv.Atoi(raw)
			if err != nil || *dst < 1 || *dst > 10000 {
				return c, fmt.Errorf("%s must be 1..10000", name)
			}
		}
	}
	if c.fallback > c.storm || c.storm > c.rate {
		return c, errors.New("expected local <= storm <= normal dispatch rate")
	}
	for _, r := range routes {
		if r.Owner == "" || r.Tenant == "" || len(r.AdditionalAlertNames) >= routing.MaxRules {
			return c, errors.New("hotspots require registered owners and at most 64 rules per route")
		}
	}
	return c, nil
}

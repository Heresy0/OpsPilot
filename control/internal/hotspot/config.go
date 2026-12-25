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

// maxDispatchSetting 与 Redis 令牌桶脚本中的速率、容量校验上限一致。
const maxDispatchSetting = 10000

type Config struct {
	mode, namespace              string
	rate, storm, burst, fallback int
	options                      *redis.Options
}

func ParseConfig(get func(string) string, routes []routing.Route) (Config, error) {
	cfg := Config{
		mode:      get("OPSPILOT_HOTSPOT_MODE"),
		namespace: get("OPSPILOT_REDIS_NAMESPACE"),
		rate:      120,
		storm:     40,
		burst:     12,
		fallback:  20,
	}
	if cfg.mode == "" || cfg.mode == "off" {
		cfg.mode = "off"
		return cfg, nil
	}
	if cfg.mode != "observe" && cfg.mode != "enforce" {
		return cfg, errors.New("invalid OPSPILOT_HOTSPOT_MODE")
	}
	if !routing.ValidName(cfg.namespace) {
		return cfg, errors.New("enable hotspots with an explicit OPSPILOT_REDIS_NAMESPACE")
	}
	raw := get("OPSPILOT_REDIS_URL")
	address, parseErr := url.Parse(raw)
	opts, err := redis.ParseURL(raw)
	if parseErr != nil || address.Hostname() == "" || err != nil || (address.Scheme != "redis" && address.Scheme != "rediss") ||
		strings.ContainsAny(raw, "?#") || len(raw) > 2048 || opts.DB < 0 {
		return cfg, errors.New("invalid OPSPILOT_REDIS_URL")
	}
	// 计数或扣减令牌发生超时时，Redis 端可能已经执行成功，禁止客户端自动重放。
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
	cfg.options = opts
	for name, dst := range map[string]*int{
		"OPSPILOT_DISPATCH_RATE":       &cfg.rate,
		"OPSPILOT_DISPATCH_STORM_RATE": &cfg.storm,
		"OPSPILOT_DISPATCH_BURST":      &cfg.burst,
		"OPSPILOT_DISPATCH_LOCAL_RATE": &cfg.fallback,
	} {
		if raw := get(name); raw != "" {
			*dst, err = strconv.Atoi(raw)
			if err != nil || *dst < 1 || *dst > maxDispatchSetting {
				return cfg, fmt.Errorf("%s must be 1..%d", name, maxDispatchSetting)
			}
		}
	}
	if cfg.fallback > cfg.storm || cfg.storm > cfg.rate {
		return cfg, errors.New("expected local <= storm <= normal dispatch rate")
	}
	for _, r := range routes {
		if r.Owner == "" || r.Tenant == "" || len(r.AdditionalAlertNames) >= routing.MaxRules {
			return cfg, errors.New("hotspots require registered owners and at most 64 rules per route")
		}
	}
	return cfg, nil
}

package main

import (
	"context"
	"errors"
	"fmt"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"
)

const (
	bucketSeconds = 5
	windowSeconds = 60
	bucketTTL     = 120
	pipelineSize  = 96
	maxRules      = 64
)

type hotspotConfig struct {
	mode, namespace              string
	rate, storm, burst, fallback int
	options                      *redis.Options
}

func parseHotspots(get func(string) string, routes []config) (hotspotConfig, error) {
	c := hotspotConfig{mode: get("OPSPILOT_HOTSPOT_MODE"), namespace: get("OPSPILOT_REDIS_NAMESPACE"),
		rate: 120, storm: 40, burst: 12, fallback: 20}
	if c.mode == "" || c.mode == "off" {
		c.mode = "off"
		return c, nil
	}
	if c.mode != "observe" && c.mode != "enforce" {
		return c, errors.New("invalid OPSPILOT_HOTSPOT_MODE")
	}
	if !scopeName.MatchString(c.namespace) {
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
		if r.owner == "" || r.tenant == "" || len(r.additionalAlertNames) >= maxRules {
			return c, errors.New("hotspots require registered owners and at most 64 rules per route")
		}
	}
	return c, nil
}

type counterBackend interface {
	write(context.Context, []increment) error
	heartbeat(context.Context, []string, int64, bool) error
	read(context.Context, string, []string, int64) (map[string]counts, bool, error)
	ping(context.Context) error
}

type rateBackend interface {
	take(context.Context, string, int, int) (time.Duration, error)
}

type redisBackend struct{ client *redis.Client }

func (b redisBackend) ping(ctx context.Context) error { return b.client.Ping(ctx).Err() }

const addCounts = `
redis.call('HINCRBY',KEYS[1],'firing',ARGV[1])
redis.call('HINCRBY',KEYS[1],'resolved',ARGV[2])
redis.call('HINCRBY',KEYS[1],'new_jobs',ARGV[3])
redis.call('HINCRBY',KEYS[1],'new_instances',ARGV[4])
redis.call('HINCRBY',KEYS[1],'new_members',ARGV[5])
redis.call('HINCRBY',KEYS[1],'new_events',ARGV[6])
redis.call('EXPIRE',KEYS[1],ARGV[7])
return 1`

func bucketKey(prefix, rule string, at int64) string {
	return prefix + ":" + rule + ":" + strconv.FormatInt(at, 10)
}

func (b redisBackend) write(ctx context.Context, group []increment) error {
	for len(group) > 0 {
		n := min(len(group), pipelineSize)
		_, err := b.client.Pipelined(ctx, func(p redis.Pipeliner) error {
			for _, d := range group[:n] {
				p.Eval(ctx, addCounts, []string{bucketKey(d.prefix, d.rule, d.bucket)}, d.Firing, d.Resolved, d.NewJobs, d.NewInstances, d.NewMembers, d.NewEvents, bucketTTL)
			}
			return nil
		})
		if err != nil {
			return err
		}
		group = group[n:]
	}
	return nil
}

// A missing heartbeat is never interpreted as an empty, healthy bucket.
// "!" is outside the registered rule alphabet. A partial writer must win
// over any other receiver reporting a healthy bucket.
const writeBeat = `
if ARGV[1]=='0' or redis.call('GET',KEYS[1])~='0' then
  redis.call('SET',KEYS[1],ARGV[1],'EX',ARGV[2])
end
return 1`

func (b redisBackend) heartbeat(ctx context.Context, prefixes []string, at int64, valid bool) error {
	ok := 0
	if valid {
		ok = 1
	}
	_, err := b.client.Pipelined(ctx, func(p redis.Pipeliner) error {
		for _, key := range prefixes {
			p.Eval(ctx, writeBeat, []string{bucketKey(key, "!", at)}, ok, bucketTTL)
		}
		return nil
	})
	return err
}

// A V1.1 bucket has only three fields. Reject partially written extensions.
func parseCounts(values []any) (counts, error) {
	var c counts
	if len(values) == 6 && values[3] == nil && values[4] == nil && values[5] == nil {
		values = values[:3]
	}
	if len(values) != 3 && len(values) != 6 {
		return c, errors.New("invalid count fields")
	}
	if len(values) == 3 && values[0] == nil && values[1] == nil && values[2] == nil {
		return c, nil
	}
	for i, target := range []*int64{&c.Firing, &c.Resolved, &c.NewJobs, &c.NewInstances, &c.NewMembers, &c.NewEvents}[:len(values)] {
		raw, _ := values[i].(string)
		n, err := strconv.ParseInt(raw, 10, 48)
		if err != nil || n < 0 {
			return counts{}, errors.New("invalid count value")
		}
		*target = n
	}
	if c.NewJobs > c.Firing || c.NewInstances > c.Firing+c.Resolved || c.NewMembers > min(c.NewInstances, c.Firing) || c.NewEvents > c.NewMembers {
		return counts{}, errors.New("inconsistent count value")
	}
	return c, nil
}

func (b redisBackend) read(ctx context.Context, prefix string, rules []string, end int64) (map[string]counts, bool, error) {
	result := make(map[string]counts, len(rules))
	beats := make([]string, 0, windowSeconds/bucketSeconds)
	for at := end - windowSeconds; at < end; at += bucketSeconds {
		beats = append(beats, bucketKey(prefix, "!", at))
	}
	flags, err := b.client.MGet(ctx, beats...).Result()
	if err != nil {
		return nil, false, err
	}
	complete := len(flags) == len(beats)
	for _, flag := range flags {
		complete = complete && flag == "1"
	}
	// At most eight rules x twelve buckets in one pipeline.
	for len(rules) > 0 {
		n := min(len(rules), pipelineSize/(windowSeconds/bucketSeconds))
		var commands []*redis.SliceCmd
		_, err = b.client.Pipelined(ctx, func(p redis.Pipeliner) error {
			for _, name := range rules[:n] {
				for at := end - windowSeconds; at < end; at += bucketSeconds {
					commands = append(commands, p.HMGet(ctx, bucketKey(prefix, name, at), "firing", "resolved", "new_jobs", "new_instances", "new_members", "new_events"))
				}
			}
			return nil
		})
		if err != nil {
			return nil, false, err
		}
		for i, cmd := range commands {
			value, err := parseCounts(cmd.Val())
			if err != nil {
				return nil, false, err
			}
			rule := rules[i/(windowSeconds/bucketSeconds)]
			result[rule] = result[rule].plus(value)
		}
		rules = rules[n:]
	}
	return result, complete, nil
}

// Server time in microseconds stays exactly representable for current dates.
// Never move the refill timestamp backwards. A rate change uses the smaller
// rate for elapsed time and immediately clamps a reduced capacity.
const takeToken = `
local stamp=redis.call('TIME')
local now=tonumber(stamp[1])*1000000+tonumber(stamp[2])
local rate,capacity=tonumber(ARGV[1]),tonumber(ARGV[2])
local old=redis.call('HMGET',KEYS[1],'tokens','us','rate')
local balance,last,previous=tonumber(old[1]),tonumber(old[2]),tonumber(old[3])
if not old[1] and not old[2] and not old[3] then
  balance,last,previous=capacity,now,rate
elseif not (balance and balance>=0 and balance<=10000 and last and last>0 and last<9007199254740992
            and previous and previous>=1 and previous<=10000) then
  return redis.error_reply('invalid dispatch bucket')
end
local elapsed=math.max(0,now-last)
local refill=math.min(rate,previous)
local tokens=math.min(capacity,balance+elapsed*refill/1000000)
local wait=0
if tokens>=1 then
  tokens=tokens-1
else
  wait=math.max(0,last-now)+math.ceil((1-tokens)*1000000/rate)
end
redis.call('HSET',KEYS[1],'tokens',string.format('%.15g',tokens),'us',string.format('%.0f',math.max(last,now)),'rate',rate)
redis.call('EXPIRE',KEYS[1],math.ceil(capacity/rate)+60)
return {wait, math.max(0,last-now)}`

func (b redisBackend) take(ctx context.Context, key string, rate, capacity int) (time.Duration, error) {
	reply, err := b.client.Eval(ctx, takeToken, []string{key}, rate, capacity).Int64Slice()
	if err != nil {
		return 0, err
	}
	if len(reply) != 2 || reply[0] < 0 || reply[1] < 0 {
		return 0, errors.New("invalid dispatch permit")
	}
	if reply[1] > 0 {
		clockRegressions.Add(1)
	}
	return time.Duration(min(reply[0], 1000000)) * time.Microsecond, nil
}

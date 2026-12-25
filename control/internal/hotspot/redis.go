package hotspot

import (
	"context"
	"errors"
	"strconv"
	"time"

	"github.com/redis/go-redis/v9"

	"opspilot/control/internal/intake"
	"opspilot/control/internal/metrics"
)

const (
	bucketSeconds       = 5
	windowSeconds       = 60
	bucketTTL           = 120
	pipelineSize        = 96
	bucketsPerWindow    = windowSeconds / bucketSeconds
	rulesPerPipeline    = pipelineSize / bucketsPerWindow
	heartbeatRule       = "!" // 注册规则名不含此字符，专用于标记时间桶是否完整。
	maxPermitWaitMicros = 1_000_000
)

type counterBackend interface {
	write(context.Context, []increment) error
	heartbeat(context.Context, []string, int64, bool) error
	read(context.Context, string, []string, int64) (map[string]intake.Counts, bool, error)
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
				key := bucketKey(d.prefix, d.rule, d.bucket)
				p.Eval(ctx, addCounts, []string{key}, d.Firing, d.Resolved, d.NewJobs,
					d.NewInstances, d.NewMembers, d.NewEvents, bucketTTL)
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

// 心跳缺失意味着数据不完整。多个接收器共享时间桶时，任一写入方标记的缺口都不能被覆盖。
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
			p.Eval(ctx, writeBeat, []string{bucketKey(key, heartbeatRule, at)}, ok, bucketTTL)
		}
		return nil
	})
	return err
}

// V1.1 只有前三个计数。扩展字段必须全部缺失或全部有效，避免把部分写入当成零。
func parseCounts(values []any) (intake.Counts, error) {
	var c intake.Counts
	if len(values) == 6 && values[3] == nil && values[4] == nil && values[5] == nil {
		values = values[:3]
	}
	if len(values) != 3 && len(values) != 6 {
		return c, errors.New("invalid count fields")
	}
	if len(values) == 3 && values[0] == nil && values[1] == nil && values[2] == nil {
		return c, nil
	}
	fields := []*int64{&c.Firing, &c.Resolved, &c.NewJobs, &c.NewInstances, &c.NewMembers, &c.NewEvents}
	for i, target := range fields[:len(values)] {
		raw, _ := values[i].(string)
		n, err := strconv.ParseInt(raw, 10, 48)
		if err != nil || n < 0 {
			return intake.Counts{}, errors.New("invalid count value")
		}
		*target = n
	}
	if c.NewJobs > c.Firing || c.NewInstances > c.Firing+c.Resolved ||
		c.NewMembers > min(c.NewInstances, c.Firing) || c.NewEvents > c.NewMembers {
		return intake.Counts{}, errors.New("inconsistent count value")
	}
	return c, nil
}

func (b redisBackend) read(ctx context.Context, prefix string, rules []string, end int64) (map[string]intake.Counts, bool, error) {
	result := make(map[string]intake.Counts, len(rules))
	beats := make([]string, 0, bucketsPerWindow)
	for at := end - windowSeconds; at < end; at += bucketSeconds {
		beats = append(beats, bucketKey(prefix, heartbeatRule, at))
	}
	flags, err := b.client.MGet(ctx, beats...).Result()
	if err != nil {
		return nil, false, err
	}
	complete := len(flags) == len(beats)
	for _, flag := range flags {
		complete = complete && flag == "1"
	}
	// 每条规则一次读取整个窗口，按流水线命令上限分批。
	for len(rules) > 0 {
		n := min(len(rules), rulesPerPipeline)
		var commands []*redis.SliceCmd
		_, err = b.client.Pipelined(ctx, func(p redis.Pipeliner) error {
			for _, name := range rules[:n] {
				for at := end - windowSeconds; at < end; at += bucketSeconds {
					key := bucketKey(prefix, name, at)
					cmd := p.HMGet(ctx, key, "firing", "resolved", "new_jobs", "new_instances", "new_members", "new_events")
					commands = append(commands, cmd)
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
			rule := rules[i/bucketsPerWindow]
			result[rule] = result[rule].Plus(value)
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
		metrics.ClockRegressions.Add(1)
	}
	return time.Duration(min(reply[0], maxPermitWaitMicros)) * time.Microsecond, nil
}

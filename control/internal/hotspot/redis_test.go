package hotspot

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"opspilot/control/internal/intake"
	"opspilot/control/internal/metrics"
)

// A dedicated, disposable server on a lab port. No FLUSHDB, no glob deletes.
func redisForTest(t *testing.T) (redisBackend, string) {
	t.Helper()
	raw := os.Getenv("OPSPILOT_REDIS_TEST_URL")
	if raw == "" {
		t.Skip("requires disposable loopback Redis on database 15")
	}
	c, err := ParseConfig(func(k string) string {
		return map[string]string{"OPSPILOT_REDIS_URL": raw, "OPSPILOT_REDIS_NAMESPACE": "qa", "OPSPILOT_HOTSPOT_MODE": "enforce"}[k]
	}, nil)
	if err != nil || c.options.DB != 15 || !strings.HasPrefix(c.options.Addr, "127.0.0.1:") {
		t.Fatal("expected disposable loopback Redis database 15")
	}
	backend := redisBackend{redis.NewClient(c.options)}
	t.Cleanup(func() { backend.client.Close() })
	if err := backend.ping(t.Context()); err != nil {
		t.Fatal(err)
	}
	buf := make([]byte, 12)
	if _, err := rand.Read(buf); err != nil {
		t.Fatal(err)
	}
	return backend, "ops:v11:test:" + hex.EncodeToString(buf)
}

func TestRedisWindowAndHeartbeat(t *testing.T) {
	b, prefix := redisForTest(t)
	end := windowEnd(time.Now())
	ctx := t.Context()
	for i := end - windowSeconds; i < end; i += bucketSeconds {
		if err := b.heartbeat(ctx, []string{prefix}, i, true); err != nil {
			t.Fatal(err)
		}
	}
	data := []increment{
		{counterKey{prefix, "Worker", end - windowSeconds}, intake.Counts{Firing: 10, Resolved: 1, NewJobs: 5, NewInstances: 7, NewMembers: 3, NewEvents: 2}},
		{counterKey{prefix, "Worker", end - bucketSeconds}, intake.Counts{Firing: 8}},
		{counterKey{prefix, "Worker", end}, intake.Counts{Firing: 1, NewJobs: 1}},
		{counterKey{prefix, "Worker", end - windowSeconds - bucketSeconds}, intake.Counts{Firing: 1, NewJobs: 1}},
	}
	if err := b.write(ctx, data); err != nil {
		t.Fatal(err)
	}
	got, ok, err := b.read(ctx, prefix, []string{"Worker", "Empty"}, end)
	if err != nil || !ok || got["Worker"] != (intake.Counts{Firing: 18, Resolved: 1, NewJobs: 5, NewInstances: 7, NewMembers: 3, NewEvents: 2}) || got["Empty"] != (intake.Counts{}) {
		t.Fatalf("bad window %v %v %v", got, ok, err)
	}
	for _, good := range []bool{false, true} {
		if err := b.heartbeat(ctx, []string{prefix}, end-bucketSeconds, good); err != nil {
			t.Fatal(err)
		}
	}
	if _, ok, err := b.read(ctx, prefix, []string{"Worker"}, end); err != nil || ok {
		t.Fatal("lost incomplete heartbeat")
	}
	if _, ok, err := b.read(ctx, prefix+"missing", []string{"Worker"}, end); err != nil || ok {
		t.Fatal("missing heartbeat read as healthy")
	}
	ttl := b.client.TTL(ctx, bucketKey(prefix, "Worker", end)).Val()
	if ttl <= time.Minute || ttl > bucketTTL*time.Second {
		t.Fatalf("TTL=%v", ttl)
	}
}

func TestRedisSharedRateClockAndReconfiguration(t *testing.T) {
	b, key := redisForTest(t)
	second, _ := redisForTest(t)
	ctx := t.Context()
	before, err := b.client.Time(ctx).Result()
	if err != nil {
		t.Fatal(err)
	}
	var allowed atomic.Int64
	var wg sync.WaitGroup
	for i := range 48 {
		wg.Go(func() {
			backend := b
			if i%2 != 0 {
				backend = second
			}
			delay, err := backend.take(ctx, key, 10, 4)
			if err != nil {
				t.Error(err)
			} else if delay == 0 {
				allowed.Add(1)
			}
		})
	}
	// The clock-rollback fixture below rewrites the same key. All competitors
	// must have returned before checking or altering their shared state.
	wg.Wait()
	watermark, err := b.client.HGet(ctx, key, "us").Int64()
	if err != nil {
		t.Fatal(err)
	}
	span := max(0, time.UnixMicro(watermark).Sub(before))
	if n := allowed.Load(); n < 4 || n > 4+int64(span.Seconds()*10) {
		t.Fatalf("shared grants %d over %v", n, span)
	}
	// Simulate a Redis wall clock that moved back. Preserve fractional tokens.
	beforeRollback := metrics.ClockRegressions.Load()
	future := time.UnixMicro(watermark).Add(10 * time.Second).UnixMicro()
	if err := b.client.HSet(ctx, key, "tokens", "0.25", "us", future).Err(); err != nil {
		t.Fatal(err)
	}
	if delay, err := b.take(ctx, key, 2, 1); err != nil || delay <= 0 {
		t.Fatal("refilled on clock regression")
	}
	balance, readErr := b.client.HMGet(ctx, key, "tokens", "us").Result()
	if readErr != nil {
		t.Fatal(readErr)
	}
	if metrics.ClockRegressions.Load() != beforeRollback+1 || balance[0] != "0.25" || balance[1] != strconv.FormatInt(future, 10) {
		t.Fatalf("fraction or watermark changed: regressions=%d balance=%v us=%v expected=%d now=%d",
			metrics.ClockRegressions.Load()-beforeRollback, balance[0], balance[1], future, b.client.Time(ctx).Val().UnixMicro())
	}
	if err := b.client.HSet(ctx, key, "tokens", "15").Err(); err != nil {
		t.Fatal(err)
	}
	if delay, err := b.take(ctx, key, 2, 1); err != nil || delay != 0 {
		t.Fatal("could not spend existing grant")
	}
	if delay, err := b.take(ctx, key, 2, 1); err != nil || delay == 0 {
		t.Fatal("capacity reduction ignored")
	}
	if ttl := b.client.TTL(ctx, key).Val(); ttl < time.Second {
		t.Fatal("key can disappear before refill")
	}
	if err := b.client.HDel(ctx, key, "tokens").Err(); err != nil {
		t.Fatal(err)
	}
	if _, err := b.take(ctx, key, 2, 1); err == nil {
		t.Fatal("damaged bucket reset to full capacity")
	}
}

func redisInfo(t *testing.T, b redisBackend) map[string]float64 {
	text, err := b.client.Info(t.Context(), "stats", "cpu", "memory").Result()
	if err != nil {
		t.Fatal(err)
	}
	info := make(map[string]float64)
	for _, line := range strings.Split(text, "\r\n") {
		if key, value, ok := strings.Cut(line, ":"); ok {
			info[key], _ = strconv.ParseFloat(value, 64)
		}
	}
	return info
}

func TestRedisWriteComparison(t *testing.T) {
	b, prefix := redisForTest(t)
	ctx := context.Background()
	// Same synthetic one-kilohertz input. Time each remote write separately
	// from wall time. Count server-side Lua commands as well as client calls.
	for _, group := range []int{1, 100} {
		key := fmt.Sprintf("%s:%d", prefix, group)
		start := time.Now()
		before := redisInfo(t, b)
		timings := []int64{}
		const events = 2000
		for i := 0; i < events; i += group {
			if delay := time.Until(start.Add(time.Duration(i) * time.Millisecond)); delay > 0 {
				time.Sleep(delay)
			}
			value := increment{counterKey{key, "Worker", 0}, intake.Counts{Firing: int64(group)}}
			at := time.Now()
			if err := b.write(ctx, []increment{value}); err != nil {
				t.Fatal(err)
			}
			timings = append(timings, time.Since(at).Microseconds())
		}
		after := redisInfo(t, b)
		recorded, err := b.client.HGet(ctx, bucketKey(key, "Worker", 0), "firing").Int64()
		if err != nil || recorded != events {
			t.Fatalf("count=%d %v", recorded, err)
		}
		slices.Sort(timings)
		res, _ := json.Marshal(map[string]any{
			"group": group, "events": events, "recorded": recorded, "calls": len(timings),
			"commands":          after["total_commands_processed"] - before["total_commands_processed"] - 1,
			"cpu_ms":            1000 * (after["used_cpu_sys"] + after["used_cpu_user"] - before["used_cpu_sys"] - before["used_cpu_user"]),
			"server_peak_bytes": after["used_memory_peak"], "p99_us": timings[(99*len(timings)+99)/100-1],
			"duration_ms": time.Since(start).Milliseconds(),
		})
		t.Log("V11_REDIS_RESULT", string(res))
	}
}

package postgres

import (
	"maps"
	"sync"
	"time"
)

// 只在锁定事件且修订号一致时复用统计。并发更新会推进修订号，未命中时回查数据库。
// 缓存不决定成员归属或建单资格。
type memberStats struct {
	revision    int64
	first, last time.Time
	levels      map[string]int
	ticketed    bool
}

const statsLimit = 128

type memberStatsCache struct {
	mu   sync.Mutex
	byID map[string]memberStats
}

func (cache *memberStatsCache) load(e *eventState) bool {
	cache.mu.Lock()
	entry, ok := cache.byID[e.id]
	cache.mu.Unlock()
	if !ok || e.revision != entry.revision {
		return false
	}
	e.first, e.last, e.ticketed = entry.first, entry.last, entry.ticketed
	e.levels = maps.Clone(entry.levels)
	return true
}

func (cache *memberStatsCache) remember(events map[string]*eventState) {
	if len(events) == 0 {
		return
	}
	cache.mu.Lock()
	defer cache.mu.Unlock()
	if cache.byID == nil {
		cache.byID = make(map[string]memberStats)
	}
	for id, e := range events {
		old, exists := cache.byID[id]
		if exists && old.revision >= e.revision {
			continue
		}
		if e.sealed != nil {
			delete(cache.byID, id)
			continue
		}
		if !exists && len(cache.byID) >= statsLimit {
			for key := range cache.byID {
				delete(cache.byID, key)
				break
			}
		}
		cache.byID[id] = memberStats{
			revision: e.revision,
			first:    e.first,
			last:     e.last,
			levels:   maps.Clone(e.levels),
			ticketed: e.ticketed,
		}
	}
}

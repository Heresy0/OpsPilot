<script setup lang="ts">
import { onMounted, onUnmounted, ref, watch } from 'vue'

type Counts = { firing: number; new_jobs: number; resolved: number
  new_instances?: number; new_members?: number; new_events?: number }
type Snapshot = {
  service: string; environment: string; version: string; source: string
  window_start: string; window_end: string; sampled_at: string
  mode: 'off' | 'observe' | 'enforce'
  state: 'NORMAL' | 'WARNING' | 'STORM' | 'UNKNOWN'
  quality: 'complete' | 'warming' | 'incomplete' | 'disabled' | 'degraded'
  quota: 'normal' | 'storm' | 'local' | 'off'
  backlog: number; total: Counts; rules: (Counts & { rule: string })[]
}

const props = defineProps<{
  service: string; environment: string; selected: string
  fetcher: (url: string, options?: RequestInit) => Promise<Response>
}>()
const emit = defineEmits<{ select: [name: string]; disabled: [value: boolean]; revoked: [] }>()
const states = { NORMAL: '平稳', WARNING: '告警增多', STORM: '告警风暴', UNKNOWN: '状态未知' }
const quality = {
  complete: '', warming: '正在收集完整的 60 秒窗口，以下仅为已收到的统计。',
  incomplete: '部分时间桶或积压采样缺失，当前统计不完整。',
  degraded: '热点统计暂不可用。请在下方核对已入库的告警。', disabled: '当前接收器未开启热点统计。'
}
const quotas = { normal: '常规配额', storm: '风暴配额', local: '本机保守配额', off: '已关闭' }
const clock = new Intl.DateTimeFormat('zh-CN', { timeStyle: 'medium', hour12: false })
const at = (value: string) => clock.format(new Date(value))
const snapshot = ref<Snapshot>(), problem = ref('')
let timer: number | undefined
let active: AbortController | undefined
let stopped = false

function cancel() {
  window.clearTimeout(timer)
  active?.abort()
  active = undefined
}

async function refresh() {
  if (stopped || active || document.hidden || !navigator.onLine) return
  const { service, environment } = props
  const request = active = new AbortController()
  const timeout = window.setTimeout(() => request.abort(), 8000)
  let again = true
  try {
    const response = await props.fetcher('/api/v1/alert-hotspots?' + new URLSearchParams({ service, environment }),
      { signal: request.signal })
    if (request !== active) return
    if ([401, 403, 404].includes(response.status)) {
      snapshot.value = undefined
      problem.value = '告警来源或访问权限已变更，请重新连接工作台。'
      again = false
      emit('revoked')
      return
    }
    if (!response.ok) throw new Error()
    const next: Snapshot = await response.json()
    if (request !== active) return
    if (next.service !== service || next.environment !== environment) throw new Error()
    snapshot.value = next
    problem.value = ''
    again = next.mode !== 'off'
    emit('disabled', !again)
  } catch {
    if (request === active) {
      snapshot.value = undefined
      problem.value = '热点摘要读取失败，将自动重试。告警列表可单独刷新。'
    }
  } finally {
    window.clearTimeout(timeout)
    if (request === active) {
      active = undefined
      if (again && !stopped && !document.hidden) timer = window.setTimeout(refresh, 5000)
    }
  }
}

function reset() {
  cancel()
  snapshot.value = undefined
  problem.value = navigator.onLine ? '' : '网络已断开，恢复连接后将重新读取热点。'
  void refresh()
}
function visibility() {
  if (document.hidden) cancel()
  else reset()
}
defineExpose({ refresh: reset })
watch(() => [props.service, props.environment], reset)
onMounted(() => {
  window.addEventListener('offline', reset)
  window.addEventListener('online', reset)
  document.addEventListener('visibilitychange', visibility)
  reset()
})
onUnmounted(() => {
  stopped = true
  cancel()
  window.removeEventListener('offline', reset)
  window.removeEventListener('online', reset)
  document.removeEventListener('visibilitychange', visibility)
})
</script>

<template>
  <section class="heat" aria-label="近一分钟热点">
    <p v-if="problem" role="alert">{{ problem }}</p>
    <p v-else-if="!snapshot" role="status">正在读取热点摘要…</p>
    <p v-else-if="snapshot.mode === 'off'">{{ quality.disabled }}</p>
    <template v-else>
      <header>
        <h2>近一分钟热点</h2>
        <span class="level" :class="snapshot.state">{{ states[snapshot.state] }}</span>
        <span>{{ snapshot.mode === 'observe' ? '仅观察 · 预计' : '限流已启用 ·' }} {{ quotas[snapshot.quota] }}</span>
        <span class="sample">窗口 {{ at(snapshot.window_start) }} – {{ at(snapshot.window_end) }} · 采样 {{ at(snapshot.sampled_at) }}</span>
      </header>
      <p v-if="snapshot.quality !== 'complete'" role="status">{{ quality[snapshot.quality] }}</p>
      <template v-if="snapshot.quality !== 'degraded'">
        <dl>
          <div><dt>触发通知</dt><dd>{{ snapshot.total.firing.toLocaleString() }}</dd></div>
          <div><dt>新增派发</dt><dd>{{ snapshot.total.new_jobs.toLocaleString() }}</dd></div>
          <div><dt>恢复通知</dt><dd>{{ snapshot.total.resolved.toLocaleString() }}</dd></div>
          <div><dt title="每 5 秒采样，包含待派发和派发中的任务">积压采样 · 每 5 秒</dt>
            <dd>{{ snapshot.quality === 'complete' ? snapshot.backlog.toLocaleString() : '—' }}</dd>
          </div>
        </dl>
        <p v-if="snapshot.total.new_events != null" class="event-counts">
          新增实例 {{ snapshot.total.new_instances }} · 归入成员 {{ snapshot.total.new_members }} · 新增事件 {{ snapshot.total.new_events }}。
          新增派发只计触发通知直接产生的任务，人工与到期建单另计。
        </p>
        <div v-if="snapshot.rules.length" class="rules">
          <button v-for="r in snapshot.rules" :key="r.rule" class="secondary" type="button"
            :aria-pressed="selected === r.rule" :disabled="selected === r.rule" @click="emit('select', r.rule)">
            <b>{{ r.rule }}</b> 触发 {{ r.firing }} · 新派发 {{ r.new_jobs }} · 恢复 {{ r.resolved }}
          </button>
        </div>
        <p v-else-if="snapshot.quality === 'complete'">这个时间窗口内没有告警通知。</p>
        <p v-if="snapshot.rules.length">触发包含重投。点击规则可筛选所有页的历史实例，恢复通知不会自动结案。</p>
      </template>
    </template>
  </section>
</template>

<style scoped>
.heat { padding: 16px 22px; border-top: 1px solid var(--divider); overflow-wrap: anywhere; }
header, .rules { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; }
h2 { margin: 0; font-size: 15px; color: var(--ink); }
.level { border-radius: 6px; padding: 3px 8px; background: var(--surface-soft); }
.NORMAL { color: var(--success); background: var(--success-bg); }
.STORM, .WARNING { color: var(--danger); background: var(--danger-bg); }
.sample { margin-left: auto; font-size: 12px; font-variant-numeric: tabular-nums; }
p { margin: 0; line-height: 1.6; }
p[role=alert] { color: var(--danger); }
header + p, .rules + p { margin-top: 10px; }
.event-counts { margin-bottom: 12px; }
dl { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin: 16px 0; }
dd { margin: 3px 0 0; font-size: 21px; font-weight: 600; font-variant-numeric: tabular-nums; color: var(--ink); }
.rules button { white-space: normal; min-height: 36px; height: auto; text-align: left; max-width: 100%; }
.rules b { margin-right: 6px; }
.rules [aria-pressed=true] { color: var(--lavender-ink); border-color: currentColor; opacity: 1; }
@media (max-width: 620px) {
  .heat { padding: 14px; }
  .sample { flex-basis: 100%; }
  dl { grid-template-columns: repeat(2, 1fr); }
}
</style>

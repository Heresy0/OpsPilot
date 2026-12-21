<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import EventView from './EventView.vue'
import EventPager from './EventPager.vue'
import { at, deliveries, eventHref, levels, reasons, requestEvent, scopeParams, tickets, validId, visibleRefresh, zone,
  type EventSummary, type Fetcher, type Page, type Scope } from './events'

const props = defineProps<{ catalog?: (Scope & { alerts_enabled?: boolean })[] | null
  route: string; fetcher: Fetcher; canOpen: boolean }>()
defineEmits<{ 'open-incident': [id: string] }>()
const sources = computed(() => props.catalog?.filter(s => s.alerts_enabled) ?? [])
const params = computed(() => new URLSearchParams(props.route.split('?')[1]))
const source = computed(() => {
  const query = params.value
  if (!query.has('service') && !query.has('environment') && !query.has('id')) return sources.value[0]
  return sources.value.find(s => s.service === query.get('service') && s.environment === query.get('environment'))
})
const id = computed(() => params.value.get('id'))
const scopeKey = (item: Scope) => scopeParams(item).toString()
function switchService(event: Event) {
  const selected = sources.value.find(s => scopeKey(s) === (event.target as HTMLSelectElement).value)
  if (selected) window.location.hash = eventHref(selected)
}
const status = ref(''), severity = ref(''), start = ref(''), end = ref('')
const list = ref<Page<EventSummary>>(), cursors = ref<string[]>([])
const pending = ref(false), error = ref('')
const stats = computed(() => {
  const rows = list.value?.items || []
  const members = rows.reduce((count, row) => count + row.total_count, 0)
  const confirmed = new Set(rows.flatMap(row => row.incident_id ? [row.incident_id] : []))
  return { members, events: rows.length, confirmed: confirmed.size, failed: rows.filter(row => row.dispatch === 'failed').length,
    ratio: members ? ((1 - rows.length / members) * 100).toFixed(1) + '%' : '无样本' }
})
let controller: AbortController | undefined
async function load(history: string[], background = false) {
  controller?.abort()
  const request = controller = new AbortController()
  if (!background) list.value = undefined
  error.value = ''
  pending.value = false
  cursors.value = history
  if (!source.value || id.value !== null) return
  if (start.value && end.value && Date.parse(start.value) >= Date.parse(end.value)) {
    error.value = '起始时间需早于截止时间。'
    return
  }
  pending.value = true
  try {
    const page = await requestEvent<Page<EventSummary>>(props.fetcher, source.value, '', request.signal, {
      status: status.value, severity: severity.value, after: history.at(-1) || '',
      start: start.value && new Date(start.value).toISOString(), end: end.value && new Date(end.value).toISOString(),
    })
    if (!request.signal.aborted) list.value = page
  } catch (e) {
    if (request.signal.aborted) return
    list.value = undefined
    error.value = e instanceof Error ? e.message : '事件列表暂不可用。'
  } finally {
    if (!request.signal.aborted) pending.value = false
  }
}
watch([source, id, status, severity, start, end], ([scope, target], [previous, oldTarget]) => {
  const returning = target === null && oldTarget != null && previous === scope
  void load(returning || (target !== null && scope === previous) ? cursors.value : [])
}, { immediate: true })
visibleRefresh(() => {
  if (source.value && id.value === null && !pending.value && !cursors.value.length) void load([], true)
})
onUnmounted(() => controller?.abort())
</script>

<template>
  <section class="events" aria-label="故障事件">
    <p v-if="catalog === undefined" role="status">正在读取服务目录…</p>
    <p v-else-if="catalog === null" role="alert">服务目录暂不可用，请重新连接工作台。</p>
    <p v-else-if="!sources.length">当前身份没有可查看的告警源，请核对服务登记和负责人。</p>
    <template v-else>
      <header class="controls">
        <label>服务与环境
          <select :value="source ? scopeKey(source) : ''" @change="switchService">
            <option v-if="!source" disabled value="">请选择登记范围</option>
            <option v-for="s in sources" :key="scopeKey(s)" :value="scopeKey(s)">{{ s.service }} · {{ s.environment }}</option>
          </select>
        </label>
        <template v-if="id === null">
          <label>监控状态<select v-model="status">
            <option value="">全部状态</option><option value="firing">触发中</option><option value="resolved">监控已恢复</option>
          </select></label>
          <label>当前等级<select v-model="severity">
            <option value="">全部等级</option><option v-for="(name, key) in levels" :key="key" :value="key">{{ name }}</option>
          </select></label>
          <label>首次接收起点<input v-model="start" type="datetime-local"></label>
          <label>首次接收截止<input v-model="end" type="datetime-local"></label>
          <button type="button" class="primary" :disabled="pending || !source" @click="load([])">刷新事件</button>
        </template>
        <a v-else-if="source" class="secondary back" :href="eventHref(source)">← 返回事件列表</a>
      </header>
      <p v-if="!source" role="alert">当前身份无权访问该服务与环境，请重新选择。</p>
      <template v-else-if="id !== null">
        <p v-if="!validId(id)" role="alert">事件编号无效，请返回列表重新选择。</p>
        <EventView v-else :key="scopeKey(source) + id" :event-id="id" :source="source" :fetcher="fetcher"
          :can-open="canOpen" @open-incident="$emit('open-incident', $event)" />
      </template>
      <section v-else aria-label="事件列表" :aria-busy="pending">
        <p v-if="error" role="alert">{{ error }}</p>
        <p v-else-if="pending && !list" role="status">正在读取事件…</p>
        <template v-if="list">
          <div class="summary">
            <div><span>本页事件</span><strong>{{ stats.events }}</strong></div>
            <div><span>归入实例</span><strong>{{ stats.members }}</strong></div>
            <div><span>事件压缩率</span><strong>{{ stats.ratio }}</strong></div>
            <div><span>已确认主单</span><strong>{{ stats.confirmed }}</strong></div>
            <div><span>派发失败</span><strong :class="{ danger: stats.failed }">{{ stats.failed }}</strong></div>
          </div>
          <p class="hint">仅统计本页事件及其所有成员。压缩率按 1 − 事件数 / 归入实例数计算。建单减少率需在同输入下与旧版本对照。</p>
          <EventPager :history="cursors" :next="list.next" :busy="pending" @turn="load">
            按首次接收倒序 · {{ zone }}
          </EventPager>
          <p v-if="!list.items.length" role="status">没有符合条件的事件。未启用聚合的告警仍可在<a href="#/alerts">告警中心</a>查询。</p>
          <article v-for="row in list.items" :key="row.event_id" :data-event-id="row.event_id">
            <div>
              <a :href="eventHref(row, row.event_id)" :title="row.event_id" class="heading">{{ row.policy }} · {{ row.event_id.slice(0, 8) }} ↗</a>
              <span>{{ row.service }} · {{ row.environment }} · {{ row.service_version }}</span>
            </div>
            <div>
              <b :class="row.status">{{ row.status === 'firing' ? '触发中' : '监控已恢复' }} · {{ row.active_count }}/{{ row.total_count }}</b>
              <span>最高 {{ levels[row.peak_severity] }} · 当前 {{ levels[row.severity] }}</span>
            </div>
            <div>
              <b :class="{ danger: row.dispatch === 'failed' }">{{ deliveries[row.dispatch] }}
                <template v-if="row.business_status"> · {{ tickets[row.business_status] }}</template>
              </b>
              <span v-if="row.dispatch === 'failed'">需人工核查 · {{ row.last_error }}</span>
              <span v-else-if="row.ticket_reason">{{ reasons[row.ticket_reason] }}</span>
              <span v-else>{{ row.active_count ? '查看策略与提单条件' : '已恢复，可人工复盘' }}</span>
            </div>
            <div class="dates">
              <span>首次 {{ at(row.opened_at) }}</span><span>变化 {{ at(row.updated_at) }}</span>
            </div>
            <div class="links">
              <a class="secondary" :href="eventHref(row, row.event_id)">查看事件</a>
              <button v-if="row.incident_id" type="button" class="primary" :disabled="!canOpen" :title="row.incident_id"
                @click="$emit('open-incident', row.incident_id)">打开主单</button>
            </div>
          </article>
          <EventPager v-if="list.items.length > 5" :history="cursors" :next="list.next" :busy="pending" @turn="load" />
        </template>
      </section>
    </template>
  </section>
</template>

<style scoped>
.events { min-width: 0; background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius);
  font-size: 13px; line-height: 1.6; color: var(--muted); overflow-wrap: anywhere; }
p, .controls, article { margin: 0; padding: 18px 22px; }
.controls { display: flex; flex-wrap: wrap; align-items: end; gap: 12px; border-bottom: 1px solid var(--divider); }
label { display: grid; gap: 5px; min-width: 0; flex: 1 1 108px; }
label:first-child, label:has(input) { flex-basis: 182px; }
.controls label:only-of-type { flex-grow: 0; flex-basis: 280px; }
.back { margin-left: auto; }
.summary { display: grid; grid-template-columns: repeat(5, 1fr); gap: 14px; padding: 18px 22px 0; }
strong { display: block; color: var(--ink); font-weight: 600; font-variant-numeric: tabular-nums; font-size: 22px; }
.hint { padding-top: 8px; font-size: 12px; }
article { border-top: 1px solid var(--divider); display: grid; align-items: center; gap: 12px 22px;
  grid-template-columns: minmax(150px, 1.25fr) 1fr 1fr auto; }
article > div { display: grid; gap: 4px; min-width: 0; }
article:hover { background: #fbfaff; }
article > .links { display: flex; gap: 10px; grid-column: 1/-1; flex-wrap: wrap; }
.heading, b { color: var(--ink); font-weight: 600; }
.heading { font-size: 15px; color: var(--lavender-ink); text-underline-offset: 4px; }
.secondary { text-decoration: none; }
.dates { font-size: 12px; font-variant-numeric: tabular-nums; }
.firing, .danger, p[role=alert] { color: var(--danger); }
.resolved { color: var(--success); }
@media (min-width: 1430px) {
  article { grid-template-columns: 1.3fr 1fr 1fr auto 185px; }
  article > .links { grid-column: auto; justify-content: end; }
}
@media (max-width: 1050px) {
  article { grid-template-columns: 1fr 1fr; }
  .summary { grid-template-columns: repeat(3, 1fr); }
}
@media (max-width: 530px) {
  p, .controls, article, .summary { padding-inline: 14px; }
  .controls label:only-of-type { flex: 1 1 160px; }
  article { grid-template-columns: 1fr; }
  .summary { grid-template-columns: 1fr 1fr; }
  label:has(input) { flex-basis: 100%; }
}
</style>

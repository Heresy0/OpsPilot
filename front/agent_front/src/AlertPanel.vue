<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import AlertHeat from './AlertHeat.vue'
import { decision, eventHref, levels as severityLabels, type PolicyMode, type TicketReason } from './events'

type Source = { service: string; environment: string; alerts_enabled?: boolean }
const dispatchLabels = { none: '无派发任务', pending: '等待派发', running: '派发中', completed: '已建单', failed: '派发失败' }
type AlertRow = {
  id: string; name: string; fingerprint: string; version: string; severity: keyof typeof severityLabels
  status: 'firing' | 'resolved'; starts_at: string; ends_at: string | null; received_at: string
  event_id?: string; ticket_mode?: PolicyMode; ticket_reason?: TicketReason; active_count?: number; min_active_instances?: number
  dispatch: keyof typeof dispatchLabels; attempts: number; last_error: string | null; incident_id: string | null
}
type Page = { items: AlertRow[]; next: string | null }
const props = defineProps<{
  catalog: Source[] | null | undefined; canOpen: boolean
  fetcher: (url: string, options?: RequestInit) => Promise<Response>
}>()
defineEmits<{ 'open-incident': [id: string] }>()
const sources = computed(() => props.catalog?.filter(s => s.alerts_enabled) ?? [])
const sourceIndex = ref(0), status = ref(''), dispatch = ref('')
const source = computed(() => sources.value[sourceIndex.value])
const page = ref<Page>(), cursors = ref<string[]>([])
const rule = ref(''), retrying = ref('')
const heat = ref<InstanceType<typeof AlertHeat>>()
const disabled = ref(false), localRule = ref('')
const groups = computed(() => {
  const counts = new Map<string, number>()
  for (const row of page.value?.items ?? []) counts.set(row.name, (counts.get(row.name) ?? 0) + 1)
  return counts
})
const visible = computed(() => page.value?.items.filter(row =>
  !disabled.value || !localRule.value || row.name === localRule.value))
function revoked() {
  controller?.abort()
  page.value = undefined
  loading.value = false
  error.value = '请重新确认当前身份和服务登记。'
}
const retry = async (id:string) => {
  if (!source.value || retrying.value) return
  const reason = window.prompt('填写重试原因，将记录操作人并沿用原工单 ID。')?.trim()
  if (!reason) return
  const {service,environment} = source.value
  const active = controller
  retrying.value = id
  try {
    const res = await props.fetcher('/api/v1/alerts/'+id+'/retry?'+new URLSearchParams({service,environment}), {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({reason}), signal:active?.signal})
    if (!res.ok) throw new Error()
    if (active===controller) await load([])
  } catch { if (active===controller && !active?.signal.aborted) error.value='重试未确认，请刷新并核对派发状态和重试权限。' }
  finally { if (retrying.value === id) retrying.value = '' }
}
const loading = ref(false), error = ref('')
const clock = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'medium', hour12: false })
const timestamp = (time: string) => clock.format(new Date(time))
let controller: AbortController | undefined

async function load(history: string[]) {
  controller?.abort()
  const request = controller = new AbortController()
  page.value = undefined
  localRule.value = ''
  error.value = ''
  loading.value = !!source.value
  cursors.value = history
  if (!source.value) return
  const { service, environment } = source.value
  const params = new URLSearchParams({ service, environment })
  if (status.value) params.set('status', status.value)
  if (dispatch.value) params.set('dispatch', dispatch.value)
  if (rule.value) params.set('rule', rule.value)
  const after = history.at(-1)
  if (after) params.set('after', after)
  try {
    const response = await props.fetcher('/api/v1/alerts?' + params, { signal: request.signal })
    const body = await response.json()
    if (request.signal.aborted) return
    if (response.ok) page.value = body
    else error.value = typeof body.detail === 'string' ? body.detail : '读取告警失败，请重新筛选。'
  } catch {
    if (!request.signal.aborted) error.value = '无法读取告警，请检查连接后重试。'
  } finally {
    if (!request.signal.aborted) loading.value = false
  }
}
watch(sources, list => { if (sourceIndex.value >= list.length) sourceIndex.value = 0 })
watch(source, () => { rule.value = ''; disabled.value = false }, { flush: 'sync' })
watch(disabled, off => { if (off) rule.value = ''; else localRule.value = '' })
watch([source, status, dispatch, rule], () => load([]), { immediate: true })
onUnmounted(() => controller?.abort())
</script>

<template>
  <section class="alerts" aria-label="告警记录" :aria-busy="loading">
    <p v-if="catalog === undefined" role="status">正在读取服务目录…</p>
    <p v-else-if="catalog === null" role="alert">服务目录暂不可用，请重新连接工作台。</p>
    <p v-else-if="!sources.length">当前身份暂无可查看的告警源。请核对服务登记中的告警来源和负责人。</p>
    <template v-else>
      <div class="filters">
        <label>服务与环境
          <select v-model="sourceIndex">
            <option v-for="(s, index) in sources" :key="index" :value="index">{{ s.service }} · {{ s.environment }}</option>
          </select>
        </label>
        <label>告警状态
          <select v-model="status">
            <option value="">全部状态</option><option value="firing">告警中</option><option value="resolved">已恢复</option>
          </select>
        </label>
        <label>派发状态
          <select v-model="dispatch">
            <option value="">全部派发</option>
            <option v-for="(label, key) in dispatchLabels" :key="key" :value="key">{{ label }}</option>
          </select>
        </label>
        <button class="primary" :disabled="loading" @click="heat?.refresh(); load([])">刷新告警</button>
      </div>
      <AlertHeat v-if="source" ref="heat" :service="source.service" :environment="source.environment"
        :fetcher="fetcher" :selected="rule" @select="rule = $event" @disabled="disabled = $event" @revoked="revoked" />
      <div class="paging">
        <span>按触发时间倒序 · {{ clock.resolvedOptions().timeZone }}</span>
        <button v-if="rule" class="secondary" @click="rule = ''">清除规则 {{ rule }} ×</button>
        <button class="secondary" :disabled="loading || !cursors.length" @click="load(cursors.slice(0, -1))">上一页</button>
        第 {{ cursors.length + 1 }} 页
        <button class="secondary" :disabled="!page?.next" @click="page?.next && load([...cursors, page.next])">下一页</button>
      </div>
      <p v-if="loading" role="status">正在读取告警…</p>
      <p v-else-if="error" role="alert">{{ error }}</p>
      <p v-else-if="!page?.items.length" role="status">没有符合当前筛选条件的告警。</p>
      <div v-if="disabled && groups.size" class="filters">本页告警组
        <button class="secondary" :disabled="!localRule" @click="localRule=''">全部</button>
        <button v-for="[name,count] in groups" :key="name" class="secondary"
          :disabled="localRule===name" @click="localRule=name">{{ name }} · {{ count }}</button>
      </div>
      <article v-for="row in visible" :key="row.id">
        <div class="event">
          <strong>{{ row.name }}</strong>
          <span class="badge" :class="row.status">{{ row.status === 'firing' ? '告警中' : '已恢复' }}</span>
          <span>级别 · {{ severityLabels[row.severity] }}</span>
          <a v-if="source && row.event_id" class="linked-event" :href="eventHref(source, row.event_id)"
            :title="row.event_id">故障事件 {{ row.event_id.slice(0, 8) }} ↗</a>
          <span v-if="row.ticket_mode">{{ decision(row.ticket_reason, row.ticket_mode, row.active_count ?? 0, row.min_active_instances) }}</span>
          <span v-else-if="row.dispatch === 'none' && row.status === 'resolved'">恢复先到，未触发建单</span>
          <span :class="{ failed: row.dispatch === 'failed' }">{{ dispatchLabels[row.dispatch] }}</span>
          <span v-if="row.event_id && ['pending', 'running'].includes(row.dispatch)">共享工单待确认</span>
          <button v-if="row.dispatch==='failed'" class="secondary" :disabled="!!retrying" @click="retry(row.id)">
            {{ retrying === row.id ? '正在确认…' : '重试派发' }}
          </button>
          <button v-if="row.incident_id" class="secondary" :disabled="!canOpen" :title="row.incident_id"
            @click="$emit('open-incident', row.incident_id)">打开工单 ↗</button>
        </div>
        <div class="times">
          <span>触发 {{ timestamp(row.starts_at) }}</span>
          <span v-if="row.ends_at">恢复 {{ timestamp(row.ends_at) }}</span>
          <span>派发 {{ row.attempts }} 次</span>
          <span v-if="row.last_error" class="failed">最近错误 {{ row.last_error }}</span>
        </div>
        <details>
          <summary>告警详情</summary>
          <div class="times">
            <span>实例 ID <code>{{ row.id }}</code></span>
            <span v-if="row.event_id">事件 ID <code>{{ row.event_id }}</code></span>
            <span>接收 {{ timestamp(row.received_at) }}</span>
            <span>版本 {{ row.version }}</span><span>指纹 <code>{{ row.fingerprint }}</code></span>
            <span v-if="row.incident_id">工单 ID <code>{{ row.incident_id }}</code></span>
          </div>
        </details>
      </article>
    </template>
  </section>
</template>

<style scoped>
.linked-event { color: var(--lavender-ink); font-weight: 600; text-underline-offset: 3px; }
.alerts { min-width: 0; background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius); font-size: 13px; color: var(--muted); }
.filters, .paging, .event, .times { display: flex; align-items: center; flex-wrap: wrap; gap: 10px 16px; }
.filters, .paging, article, p { padding: 18px 22px; }
.filters { align-items: end; }
label { display: grid; gap: 6px; flex: 1 1 130px; min-width: 0; }
label:first-child { flex: 2 1 220px; }
.paging { background: var(--surface-soft); padding-block: 10px; gap: 10px; }
.paging span { margin-right: auto; }
article { border-top: 1px solid var(--divider); overflow-wrap: anywhere; }
strong { color: var(--ink); font-size: 15px; }
.badge { border-radius: 6px; padding: 4px 8px; font-weight: 550; }
.resolved { color: var(--success); background: var(--success-bg); }
.firing { color: var(--danger); background: var(--danger-bg); }
.failed, [role=alert] { color: var(--danger); }
.event button { margin-left: auto; color: var(--lavender-ink); }
.times, details { margin-top: 10px; }
summary { cursor: pointer; width: fit-content; color: var(--lavender-ink); }
@media (max-width: 620px) {
  .filters, .paging, article, p { padding: 14px; }
  .paging span, strong { flex-basis: 100%; }
}
</style>

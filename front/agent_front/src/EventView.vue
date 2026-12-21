<script setup lang="ts">
import { computed, onUnmounted, ref } from 'vue'
import EventHistory from './EventHistory.vue'
import { at, decision, deliveries, levels, modes, notes, requestEvent, scopeParams, tickets, visibleRefresh,
  type EventDetail, type Fetcher, type Scope } from './events'

const props = defineProps<{ source: Scope; eventId: string; canOpen: boolean; fetcher: Fetcher }>()
defineEmits<{ 'open-incident': [id: string] }>()
const labels = { ticket: '人工提单', seal: '停止聚合', misgrouped: '标记误合并', retry: '重试派发' }
type Action = keyof typeof labels
type Change = { created: boolean; replayed: boolean; job_id: string | null }
const path = '/' + props.eventId
const detail = ref<EventDetail>(), refresh = ref(0)
const loading = ref(false), busy = ref(false), error = ref(''), notice = ref('')
const draft = ref<{ action: Action; reason: string; key: string; revision: number; attempted: boolean }>()
const seal = computed(() => {
  const code = detail.value?.seal_reason
  return code && Object.hasOwn(notes, code) ? notes[code] : code
})
const lifetime = new AbortController()
let controller: AbortController | undefined
async function load(background = false) {
  if (loading.value || busy.value || lifetime.signal.aborted) return
  if (!background) {
    draft.value = undefined
    error.value = ''
  }
  const read = controller = new AbortController()
  loading.value = true
  try {
    const result = await requestEvent<EventDetail>(props.fetcher, props.source, path, read.signal)
    if (!read.signal.aborted) {
      detail.value = result
      if (!background) refresh.value++
      error.value = ''
    }
  } catch (e) {
    if (read.signal.aborted) return
    detail.value = undefined
    error.value = e instanceof Error ? e.message : '事件详情暂不可用。'
  } finally {
    if (!read.signal.aborted) loading.value = false
  }
}
function begin(action: Action) {
  if (!detail.value || busy.value || draft.value) return
  if (loading.value) {
    controller?.abort()
    loading.value = false
  }
  notice.value = error.value = ''
  draft.value = { action, revision: detail.value.revision, key: crypto.randomUUID(), reason: '', attempted: false }
}
async function apply() {
  const change = draft.value
  if (!change || !change.reason.trim() || !detail.value || busy.value || loading.value) return
  const { action, reason, revision, key } = change
  busy.value = true
  change.attempted = true
  notice.value = error.value = ''
  const signal = lifetime.signal
  try {
    if (action === 'retry') {
      // Retries always use the original dispatch. The receiver checks that it still failed.
      const id = detail.value.trigger_alert_id
      if (!id || detail.value.dispatch !== 'failed') throw new Error('请先核对派发状态。')
      const response = await props.fetcher('/api/v1/alerts/' + id + '/retry?' + scopeParams(props.source), {
        method: 'POST', signal: AbortSignal.any([signal, AbortSignal.timeout(10000)]),
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ reason: reason.trim() }),
      })
      if (!response.ok) throw new Error('派发重试未确认，请刷新核对状态和权限。')
      notice.value = '已申请重试原派发任务，请核对回执。'
    } else {
      const ticket = action === 'ticket'
      const result = await requestEvent<Change>(props.fetcher, props.source, path + (ticket ? '/ticket' : '/seal'), signal, {}, {
        reason: reason.trim(), expected_revision: revision, request_key: key,
        ...(!ticket && { misgrouped: action === 'misgrouped' }),
      })
      notice.value = ticket ? (result.created ? '已申请建单，等待回执。' : '已沿用原派发任务。')
        : (action === 'misgrouped' ? '已记录误合并并停止聚合。' : '已停止聚合，保留原成员与派发。')
    }
    draft.value = undefined
  } catch (e) {
    if (!signal.aborted) error.value = e instanceof Error && e.name === 'Error' ? e.message : '操作结果未确认，请刷新核对。'
  } finally {
    busy.value = false
  }
  if (notice.value && !signal.aborted) await load()
}
void load()
visibleRefresh(() => { if (!draft.value && !error.value) void load(true) }, 15000)
onUnmounted(() => { lifetime.abort(); controller?.abort() })
</script>

<template>
  <section aria-label="事件详情" :aria-busy="loading || busy">
    <div class="top">
      <div>
        <h2>{{ detail?.policy || '故障事件' }} <small v-if="detail">修订 {{ detail.revision }}</small></h2>
        <code>{{ eventId }}</code>
      </div>
      <button type="button" class="secondary" :disabled="loading || busy" @click="notice = ''; load()">刷新详情</button>
    </div>
    <p v-if="loading && !detail" role="status">正在读取事件详情…</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="notice" role="status" class="resolved">{{ notice }}</p>
    <template v-if="detail">
      <div class="overview">
        <div>
          <span>监控状态</span>
          <b :class="detail.status">{{ detail.status === 'firing' ? '触发中' : '监控已恢复' }}</b>
          <span>活动 {{ detail.active_count }}/{{ detail.total_count }} · 最高 {{ levels[detail.peak_severity] }}</span>
          <span v-if="detail.resolved_at">监控恢复于 {{ at(detail.resolved_at) }}</span>
        </div>
        <div>
          <span>关联窗口 · {{ detail.policy_snapshot.window_seconds }} 秒</span>
          <b>{{ detail.sealed_at ? '已封窗 · ' + seal : Date.parse(detail.observed_at) >= Date.parse(detail.accept_until) ? '窗口已到期，等待补扫' : '可接收新成员' }}</b>
          <span>首次 {{ at(detail.opened_at) }}</span><span>截止 {{ at(detail.accept_until) }}</span>
          <span v-if="detail.sealed_at">封窗 {{ at(detail.sealed_at) }}</span>
        </div>
        <div>
          <span>主工单</span>
          <b :class="{ firing: detail.dispatch === 'failed' }">{{ deliveries[detail.dispatch] }}
            <template v-if="detail.business_status"> · {{ tickets[detail.business_status] }}</template>
          </b>
          <span>{{ decision(detail.ticket_reason, detail.policy_snapshot.ticket_mode, detail.active_count, detail.policy_snapshot.min_active_instances) }}</span>
          <span v-if="detail.last_error" class="firing">请核查派发 · {{ detail.last_error }}</span>
          <span v-if="detail.job_id && !detail.incident_id">仅有派发 ID，工单待确认。</span>
        </div>
      </div>
      <div class="basis">
        <h3>聚合依据</h3>
        <div>{{ detail.service }} · {{ detail.environment }} · {{ detail.service_version }}，同一登记来源和固定窗口内，命中
          <strong>{{ detail.policy }}</strong> 第 {{ detail.policy_revision }} 版。</div>
        <div>匹配规则 {{ detail.policy_snapshot.rules.join('、') }}</div>
        <div>策略 {{ modes[detail.policy_snapshot.ticket_mode] }}
          <template v-if="detail.policy_snapshot.min_active_instances"> · {{ detail.policy_snapshot.min_active_instances }} 个活动实例达标，到期仍有活动实例则补单</template>
          <span> · 紧急、高等级与未知等级立即建单。</span>
        </div>
        <div>主告警 ID <code>{{ detail.primary_alert_id }}</code></div>
        <div v-if="detail.job_id">派发 ID <code>{{ detail.job_id }}</code> · 建单修订 {{ detail.event_revision }}</div>
        <div>最近变化 {{ at(detail.updated_at) }} · 观测于 {{ at(detail.observed_at) }}</div>
      </div>
      <div class="actions">
        <button v-if="detail.incident_id" type="button" class="primary" :disabled="!canOpen || busy" :title="detail.incident_id"
          @click="$emit('open-incident', detail.incident_id)">打开主工单 ↗</button>
        <template v-if="!draft">
          <button v-if="!detail.job_id" type="button" class="primary" @click="begin('ticket')">人工提单</button>
          <button v-if="detail.dispatch === 'failed'" type="button" class="secondary" @click="begin('retry')">重试派发</button>
          <button v-if="!detail.sealed_at" type="button" class="secondary" @click="begin('seal')">停止聚合</button>
          <button type="button" class="secondary" @click="begin('misgrouped')">标记误合并</button>
        </template>
      </div>
      <form v-if="draft" @submit.prevent="apply">
        <label>{{ labels[draft.action] }}原因 · 修订 {{ draft.revision }}
          <input v-model="draft.reason" :readonly="draft.attempted" required maxlength="240" placeholder="简述核查依据，原因将记录到时间线">
        </label>
        <div v-if="draft.action === 'ticket'">同一事件沿用唯一主单。人工提单也会核对已登记的自动诊断授权。</div>
        <div v-else-if="draft.action === 'retry'">按原派发 ID 重试。请先核对失败原因。</div>
        <div v-else>将停止接收新成员。原告警、工单和待处理的到期判定均保留。</div>
        <div v-if="draft.attempted && !busy">结果未确认时请先刷新核对。刷新只读取状态，不会再次提交。</div>
        <div class="buttons">
          <button type="submit" class="primary" :disabled="busy || !draft.reason.trim() || (draft.attempted && draft.action === 'retry')">
            {{ busy ? '提交中…' : draft.attempted ? '重试原请求' : '确认' + labels[draft.action] }}</button>
          <button type="button" class="secondary" :disabled="busy" @click="draft = undefined; error = ''">取消</button>
        </div>
      </form>
      <EventHistory :detail="detail" :fetcher="fetcher" :refresh="refresh" />
    </template>
  </section>
</template>

<style scoped>
section { min-width: 0; }
h2, h3, p { margin: 0; }
h2, h3, b { font-size: 15px; font-weight: 600; color: var(--ink); }
h2 { font-size: 20px; }
small { font-size: 13px; font-weight: 400; color: var(--muted); }
code { font-size: 12px; }
.top, .actions, .buttons { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
.top { justify-content: space-between; padding: 18px 22px; }
.top > div { min-width: 0; }
.overview { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 18px; padding: 18px 22px; background: var(--surface-soft); }
.overview > div, .basis, form, label { display: grid; gap: 4px; align-content: start; min-width: 0; }
.basis { padding: 16px 22px; }
.actions, p { padding: 0 22px 16px; }
form { gap: 10px; margin: 0 22px 18px; padding: 16px; border-radius: 10px; background: var(--surface-lavender); }
.firing, p[role=alert] { color: var(--danger); }
.resolved { color: var(--success); }
@media (max-width: 770px) {
  .overview { grid-template-columns: 1fr; gap: 12px; }
  .top, .overview, .basis, .actions, p { padding-inline: 14px; }
  form { margin-inline: 14px; }
}
</style>

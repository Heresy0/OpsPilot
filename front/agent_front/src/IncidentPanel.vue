<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { readEvents } from './sse'
import ReportView from './ReportView.vue'
import { at, eventHref, explain, reasons, requestEvent, visibleRefresh, type EventDetail, type Snapshot, type TicketReason } from './events'
import RepairPanel from './RepairPanel.vue'
import FollowupPanel from './FollowupPanel.vue'
import GrafanaEvidence from './GrafanaEvidence.vue'
import type { RepairRecommendation } from './repairs'

type Fields = { title: string; symptoms: string; service: string; environment: string; service_version: string;
  purpose: 'diagnosis' | 'status_check';
  start: string; end: string; occurred_at: string; impact: string; reported_severity: string; demo_case_id: string | null }
type Incident = Fields & { id: string; event_id?: string; event_revision?: number; ticket_reason?: TicketReason; updated_at: string; revision: number; latest_run_id: string | null; business_status: string }
type Demo = { case_id: string; synthetic: boolean; fields: Fields }
type Service = { service: string; environment: string; service_version: string; metrics: { name: string; unit: string }[]; alerts_enabled?: boolean }
type Result = { run_id: string; status: string; business_result: string; review_status: string; final: string; execution_mode?: string;
  event_snapshot?: Snapshot; engine_id?: string; repair_eligible?: boolean;
  followup?: { parent_run_id: string; submissions: { submitted_by: string; submitted_at: string; note: string; observations: { source_name: string; service: string; observed_at: string; content: string }[] }[] };
  run_summary: { model_calls?: number; tool_calls?: number; termination_reason?: string; duration_ms?: number };
  purpose?: 'diagnosis' | 'status_check';
  output?: { findings?: unknown[]; hypotheses?: unknown[]; recommended_actions?: RepairRecommendation[]; missing_information?: string[]; escalation_team?: string };
  evidence?: { evidence_id: string; kind: string; excerpt: string; payload: unknown; locator: string; data_version: string; hash: string }[];
  task_results?: unknown[]; reviews?: unknown[]; negotiation?: unknown[]; incident_snapshot?: Incident }
type RunEvent = { seq: number; type: string; role?: string; name?: string; status?: string; reason?: string; message?: string }
const tabs = [
  { id: 'info', label: '工单信息' },
  { id: 'diagnosis', label: '诊断' },
  { id: 'evidence', label: '观测图表' },
  { id: 'history', label: '历史' },
] as const
type TicketTab = typeof tabs[number]['id']
const props = defineProps<{ ready: boolean; workbenchActive: boolean; tenantId: string; userId: string; role: string; repairsEnabled: boolean; demoIncidentId?: string;
  fetcher: (url: string, options?: RequestInit) => Promise<Response> }>()
const emit = defineEmits<{ 'service-catalog': [catalog: Service[] | null] }>()
const items = ref<Incident[]>([]), demos = ref<Demo[]>([]), services = ref<Service[]>([]), selected = ref<Incident | null>(null)
const currentEvent = ref<EventDetail>(), eventProblem = ref('')
let eventReader: AbortController | undefined
async function checkEvent() {
  const ticket = selected.value
  eventReader?.abort()
  if (!ticket?.event_id || props.role !== 'operator' || !props.workbenchActive) return
  const request = eventReader = new AbortController()
  try {
    const latest = await requestEvent<EventDetail>(props.fetcher, ticket, '/' + ticket.event_id, request.signal)
    if (request.signal.aborted) return
    if (latest.event_id !== ticket.event_id || latest.incident_id !== ticket.id) throw new Error('事件回执待核查。')
    currentEvent.value = latest
    eventProblem.value = ''
  } catch (e) {
    if (request.signal.aborted) return
    currentEvent.value = undefined
    eventProblem.value = e instanceof Error ? e.message : '暂时无法核对事件。'
  }
}
watch([selected, () => props.workbenchActive], () => {
  currentEvent.value = undefined
  eventProblem.value = ''
  void checkEvent()
})
visibleRefresh(() => void checkEvent())
onUnmounted(() => eventReader?.abort())
const activeTab = ref<TicketTab>('info')
const creating = ref(false), mobileDetailOpen = ref(false)
const listHeading = ref<HTMLHeadingElement | null>(null)
const editorHeading = ref<HTMLHeadingElement | null>(null)
const tabList = ref<HTMLElement | null>(null)
let listFocusTarget: HTMLElement | null = null
const showDetail = async (trigger: EventTarget | null) => {
  listFocusTarget = trigger instanceof HTMLElement ? trigger : null
  mobileDetailOpen.value = true
  await nextTick()
  editorHeading.value?.focus()
}
const returnToList = async () => {
  mobileDetailOpen.value = false
  await nextTick()
  if (listFocusTarget?.isConnected) listFocusTarget.focus()
  else listHeading.value?.focus()
}
const handleTabKey = async (event: KeyboardEvent, index: number) => {
  let target: number
  switch (event.key) {
    case 'ArrowLeft': target = (index - 1 + tabs.length) % tabs.length; break
    case 'ArrowRight': target = (index + 1) % tabs.length; break
    case 'Home': target = 0; break
    case 'End': target = tabs.length - 1; break
    default: return
  }
  event.preventDefault()
  activeTab.value = tabs[target]!.id
  await nextTick()
  tabList.value?.querySelector<HTMLButtonElement>('[aria-selected="true"]')?.focus()
}
const chosenService = ref(''), paidAuthorized = ref(false)
const chosenDemo = ref(''), error = ref(''), notice = ref(''), busy = ref(false), connecting = ref(false)
const repairBusy = ref(false), followupBusy = ref(false)
const result = ref<Result | null>(null), runId = ref(''), runStatus = ref(''), events = ref<RunEvent[]>([])
const offset = ref(0), mode = ref('scripted_control_only'), modelBudget = ref(12), toolBudget = ref(8)
const cause = ref(''), resolution = ref(''), labels = ref(''), codes = ref('')
const emptyFields = (): Fields => {
  const end = new Date()
  return { title: '', symptoms: '', purpose: 'diagnosis', service: '', environment: 'staging', service_version: '',
    start: new Date(end.getTime() - 24 * 3600000).toISOString(), end: end.toISOString(), occurred_at: end.toISOString(),
    impact: '', reported_severity: 'unknown', demo_case_id: null }
}
const form = ref<Fields>(emptyFields())
const key = `incident.workspace.${props.tenantId}.${props.userId}`
type Saved = { incidentId: string; runId?: string; seq?: number; queued?: boolean; pending?: { request_key: string; execution_mode: string; model_budget?: number; tool_budget?: number }; confirmationKey?: string }
const queueEnabled = ref(false)
const saved = ref<Saved | null>(null)
let alive = true, generation = 0, listRequest = 0, streamController: AbortController | null = null
const pageController = new AbortController()
const statuses: Record<string, string> = { open: '待排查', investigating: '诊断中', awaiting_confirmation: '待人工确认', resolved: '已解决',
  running: '运行中', completed: '执行完成', partial: '有限结果', failed: '执行失败', diagnosis_available: '诊断可查看',
  needs_information: '需要补充信息', escalation_recommended: '建议升级', status_checked: '所列观测核查完成',
  passed: '模型复核通过', not_performed: '未复核' }
const ticketHeading = computed(() => {
  if (creating.value) return '新建工单'
  return selected.value?.title || '工单详情'
})
const showDiagnosisMeta = computed(() => activeTab.value === 'diagnosis')
const showPaidOptions = computed(() => mode.value === 'live' && !props.demoIncidentId)
const runSummary = computed(() => {
  const status = statuses[runStatus.value] || runStatus.value || '正在读取'
  return `运行 ${runId.value} · ${status}${connecting.value ? ' · 正在接收事件' : ''}`
})
const resultSummary = computed(() => {
  const report = result.value
  if (!report) return ''
  const business = statuses[report.business_result] || report.business_result
  const review = statuses[report.review_status] || report.review_status
  const execution = report.execution_mode === 'scripted_control_only' ? '脚本控制演示 · ' : ''
  return `业务结果：${business} · 审查：${execution}${review}`
})
const locked = computed(() => repairBusy.value || followupBusy.value || ['investigating', 'resolved'].includes(selected.value?.business_status || ''))
const bindingKey = (row: { service: string; environment: string; service_version: string }) =>
  JSON.stringify([row.service, row.environment, row.service_version])
const selectedBinding = computed(() => services.value.find(row => bindingKey(row) === chosenService.value))
const validForm = computed(() => {
  const f = form.value, start = Date.parse(f.start), end = Date.parse(f.end), occurred = Date.parse(f.occurred_at)
  return !!f.title.trim() && !!f.symptoms.trim() && /^[A-Za-z0-9_-]{1,80}$/.test(f.service)
    && !!f.service_version.trim() && Number.isFinite(start) && Number.isFinite(end) && Number.isFinite(occurred)
    && end > start && end - start <= 86400000 && occurred >= start && occurred <= end
})
const validBudget = computed(() => Number.isInteger(modelBudget.value) && modelBudget.value >= 6 && modelBudget.value <= 16
  && Number.isInteger(toolBudget.value) && toolBudget.value >= 1 && toolBudget.value <= 24)
const purposeSaved = computed(() => !!selected.value && form.value.purpose === (selected.value.purpose || 'diagnosis'))
const permittedStart = computed(() => purposeSaved.value && (mode.value === 'live'
  ? !props.demoIncidentId && paidAuthorized.value && validBudget.value : !!selected.value?.demo_case_id))
const businessLabel = (row: Incident) => row.purpose === 'status_check' && row.business_status === 'awaiting_confirmation'
  ? '待查看核查结果' : statuses[row.business_status] || row.business_status
const localTime = (value: string) => {
  const date = new Date(value)
  return Number.isFinite(date.getTime()) ? new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 19) : ''
}
const setTime = (field: 'start' | 'end' | 'occurred_at', event: Event) => {
  const value = (event.target as HTMLInputElement).value
  form.value[field] = value ? new Date(value).toISOString() : ''
}
const setWindow = (minutes: number) => {
  const end = new Date()
  form.value.start = new Date(end.getTime() - minutes * 60000).toISOString()
  form.value.end = end.toISOString(); form.value.occurred_at = end.toISOString()
}
const confirmable = computed(() => props.role === 'operator' && selected.value?.business_status === 'awaiting_confirmation'
  && selected.value?.purpose !== 'status_check'
  && result.value && ['completed', 'partial'].includes(result.value.status)
  && result.value.incident_snapshot?.revision === selected.value.revision && selected.value.latest_run_id === result.value.run_id)
const save = () => { if (saved.value) sessionStorage.setItem(key, JSON.stringify(saved.value)) }
const api = async (url: string, options: RequestInit = {}) => {
  const response = await props.fetcher('/api/v1/' + url, { ...options, signal: options.signal || pageController.signal })
  if (!response.ok) {
    const body = await response.json().catch(() => ({}))
    throw new Error(typeof body.detail === 'string' ? explain(body.detail) : `请求失败 ${response.status}，请检查表单字段`)
  }
  return response
}
const jsonOptions = (method: string, body: unknown) => ({ method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
const canOpen = computed(() => !busy.value && !repairBusy.value && !followupBusy.value)
const guarded = async (work: () => Promise<void>) => {
  if (!canOpen.value) return
  busy.value = true; error.value = ''; notice.value = ''
  try { await work() } catch (e) { if (alive) error.value = e instanceof Error ? e.message : '操作失败' }
  finally { if (alive) busy.value = false }
}
const refreshList = async () => {
  const request = ++listRequest
  const data = await (await api(`incidents?offset=${offset.value}&limit=20`)).json()
  if (alive && request === listRequest) items.value = data.items
}
const fieldsOf = (row: Incident): Fields => {
  const fields = emptyFields()
  for (const name of Object.keys(fields) as (keyof Fields)[]) fields[name] = row[name] as never
  fields.purpose = row.purpose || 'diagnosis'
  return fields
}
const stopStream = () => { generation++; streamController?.abort(); streamController = null; connecting.value = false }
const reconnect = async () => {
  if (!selected.value) return
  stopStream()
  const current = generation, iid = selected.value.id
  const row: Incident = await (await api(`incidents/${iid}`)).json()
  if (!alive || current !== generation) return
  selected.value = row
  runId.value = row.latest_run_id || ''
  if (!runId.value) return
  if (!saved.value || saved.value.incidentId !== iid) saved.value = { incidentId: iid }
  if (saved.value.runId !== runId.value) { saved.value.runId = runId.value; saved.value.seq = 0; events.value = [] }
  saved.value.pending = undefined; save()
  const record = await (await api(`runs/${runId.value}`)).json()
  if (!alive || current !== generation) return
  runStatus.value = record.status; result.value = record.result
  // Terminal runs replay the complete process; active runs resume from the last acknowledged sequence.
  const after = record.status === 'running' ? saved.value.seq || 0 : 0
  if (!after) events.value = []
  streamController = new AbortController(); connecting.value = true
  try {
    const response = await api(`runs/${runId.value}/events?after_seq=${after}`, { signal: streamController.signal })
    await readEvents<RunEvent & Partial<Result>>(response, event => {
      if (!alive || current !== generation) return
      if (events.value.some(existing => existing.seq === event.seq)) return
      events.value.push(event)
      if (events.value.length > 300) events.value.shift()
      if (saved.value) { saved.value.seq = event.seq; save() }
      if (event.type === 'final') { result.value = event as Result; runStatus.value = event.status || ''; }
    })
    if (alive && current === generation) {
      const latest = await (await api(`incidents/${iid}`)).json()
      if (!alive || current !== generation) return
      selected.value = latest
      await refreshList()
      if (alive && current === generation && runStatus.value === 'running') throw new Error('事件连接已断开，点击重新连接继续查看。')
    }
  } finally { if (current === generation) connecting.value = false }
}
const readCurrentRun = () => {
  const request = reconnect()
  const current = generation
  void request.catch((reason: unknown) => {
    if (!alive || current !== generation || (reason instanceof Error && reason.name === 'AbortError')) return
    error.value = reason instanceof Error ? reason.message : '读取诊断结果失败'
  })
}
const view = async (row: Incident) => {
  stopStream(); selected.value = row; form.value = fieldsOf(row); chosenDemo.value = row.demo_case_id || ''
  creating.value = false
  chosenService.value = row.demo_case_id ? '' : bindingKey(row)
  paidAuthorized.value = false
  result.value = null; events.value = []; runId.value = ''; runStatus.value = ''; cause.value = ''; resolution.value = ''
  if (saved.value?.incidentId !== row.id) saved.value = { incidentId: row.id }
  mode.value = saved.value.pending?.execution_mode || (row.demo_case_id ? 'scripted_control_only' : 'live')
  if (saved.value.pending?.model_budget) modelBudget.value = saved.value.pending.model_budget
  if (saved.value.pending?.tool_budget) toolBudget.value = saved.value.pending.tool_budget
  save()
  // Keep admission buttons usable while the subscription is open.
  readCurrentRun()
}
const showTicket = async (row: Incident, trigger: EventTarget | null) => {
  if (selected.value?.id !== row.id) {
    activeTab.value = row.latest_run_id ? 'diagnosis' : 'info'
    await view(row)
  }
  await showDetail(trigger)
}
const openTicket = (row: Incident, trigger: EventTarget | null) => guarded(() => showTicket(row, trigger))
const openById = (id: string) => guarded(async () => {
  const row: Incident = await (await api(`incidents/${encodeURIComponent(id)}`)).json()
  if (!alive) return
  if (selected.value?.id === row.id && selected.value?.latest_run_id !== row.latest_run_id) {
    activeTab.value = 'diagnosis'
    await view(row)
  }
  await showTicket(row, null)
  offset.value = 0
  await refreshList()
})
const reloadServices = () => guarded(async () => {
  services.value = (await (await api('incident-services')).json()).items
  emit('service-catalog', services.value)
})
defineExpose({ openById, canOpen, reloadServices })
const newTicket = (trigger: EventTarget | null) => guarded(async () => {
  stopStream(); selected.value = null; form.value = emptyFields(); chosenDemo.value = ''
  activeTab.value = 'info'; creating.value = true
  chosenService.value = ''; paidAuthorized.value = false
  result.value = null; events.value = []; runId.value = ''; runStatus.value = ''; saved.value = null
  sessionStorage.removeItem(key); error.value = ''; notice.value = ''
  if (services.value.length === 1) { chosenService.value = bindingKey(services.value[0]!); fillService() }
  await showDetail(trigger)
})
const fillService = () => {
  const service = selectedBinding.value
  if (!service) return
  chosenDemo.value = ''; form.value.demo_case_id = null; paidAuthorized.value = false; mode.value = 'live'
  form.value.service = service.service; form.value.environment = service.environment; form.value.service_version = service.service_version
  if (!form.value.title && !form.value.symptoms) form.value.purpose = 'status_check'
  if (!form.value.title) form.value.title = `${service.service} 状态核查`
  if (!form.value.symptoms) form.value.symptoms = '请核对实际指标和运行日志，依据证据判断是否存在异常，不预设故障或强行提出修复。'
}
const fillDemo = () => {
  const demo = demos.value.find(d => d.case_id === chosenDemo.value)
  if (demo) { form.value = { ...demo.fields, purpose: demo.fields.purpose || 'diagnosis' }; chosenService.value = ''; mode.value = 'scripted_control_only'; paidAuthorized.value = false }
  else form.value.demo_case_id = null
}
const persist = () => guarded(async () => {
  if (!validForm.value) throw new Error('请填写标题、症状、服务和版本；时间窗口须有序且不超过24小时，发生时间须在窗口内。')
  const row: Incident = await (await api(selected.value ? `incidents/${selected.value.id}` : 'incidents',
    jsonOptions(selected.value ? 'PATCH' : 'POST', selected.value ? { revision: selected.value.revision, changes: form.value } : form.value))).json()
  await refreshList(); await view(row); notice.value = '工单已保存'
})
const start = (queue = false) => guarded(async () => {
  if (!selected.value || locked.value || !permittedStart.value) return
  stopStream()
  if (!saved.value || saved.value.incidentId !== selected.value.id) saved.value = { incidentId: selected.value.id }
  // Persist before POST. If the 202 response is lost, retry the same key and exact execution allowance.
  if (!saved.value.pending) saved.value.queued = queue
  saved.value.pending ||= { request_key: crypto.randomUUID(), execution_mode: mode.value,
    ...(mode.value === 'live' ? { model_budget: modelBudget.value, tool_budget: toolBudget.value } : {}) }
  save()
  if (saved.value.queued) {
    const res = await props.fetcher(`/api/v1/incidents/${selected.value.id}/queue`, {
      ...jsonOptions('POST', saved.value.pending), signal:pageController.signal })
    if (!res.ok) {
      if (res.status < 500) { saved.value.pending=undefined; saved.value.queued=false; save() }
      const body = await res.json().catch(()=>({}))
      throw new Error(typeof body.detail === 'string' ? explain(body.detail) : '提交未确认，请重试原请求。')
    }
    saved.value.pending = undefined; saved.value.queued=false; save()
    paidAuthorized.value = false
    notice.value = '已提交，请到「服务与诊断队列」查看进度。'
    return
  }
  const started = await (await api(`incidents/${selected.value.id}/diagnoses`, jsonOptions('POST', saved.value.pending))).json()
  saved.value.runId = started.run_id; saved.value.seq = 0; saved.value.pending = undefined; save()
  runId.value = started.run_id; runStatus.value = 'running'; result.value = null; events.value = []
  paidAuthorized.value = false
  readCurrentRun()
})
const confirm = () => guarded(async () => {
  if (!selected.value || !result.value || !saved.value) return
  saved.value.confirmationKey ||= crypto.randomUUID(); save()
  await api(`incidents/${selected.value.id}/resolution`, jsonOptions('POST', { request_key: saved.value.confirmationKey,
    revision: selected.value.revision, run_id: result.value.run_id, confirmed_cause: cause.value.trim(), resolution: resolution.value.trim(),
    tags: labels.value.split(',').map(s => s.trim()).filter(Boolean), error_codes: codes.value.split(',').map(s => s.trim()).filter(Boolean) }))
  selected.value = await (await api(`incidents/${selected.value.id}`)).json()
  await refreshList(); notice.value = '已人工确认解决，经验可在当前身份和适用版本下检索'
})
const followupStarted = async () => {
  const iid = selected.value?.id
  if (!iid) return
  try {
    const row = await (await api(`incidents/${iid}`)).json()
    if (!alive || selected.value?.id !== iid) return
    await view(row)
    await refreshList()
    if (alive && selected.value?.id === iid) notice.value = '已启动关联诊断，原报告可在诊断历史中查看'
  } catch (value) {
    if (alive && selected.value?.id === iid) error.value = value instanceof Error ? value.message : '请读取结果，确认关联诊断状态'
  }
}
onMounted(() => {
  if (!props.ready) return
  void guarded(async () => {
    let catalog: Service[]
    try {
      const { items, queue_enabled } = await (await api('incident-services')).json()
      queueEnabled.value = !!queue_enabled
      if (!Array.isArray(items)) throw new Error('服务目录暂不可用。')
      catalog = items
    } catch (reason) {
      if (alive) emit('service-catalog', null)
      throw reason
    }
    if (!alive) return
    services.value = catalog
    emit('service-catalog', catalog)
    demos.value = (await (await api('incident-demo-cases')).json()).items
    await refreshList()
    if (!props.demoIncidentId) {
      try { saved.value = JSON.parse(sessionStorage.getItem(key) || 'null') } catch { sessionStorage.removeItem(key) }
    }
    const initialIncidentId = saved.value?.incidentId || props.demoIncidentId
    if (initialIncidentId) {
      const row = await (await api(`incidents/${initialIncidentId}`)).json()
      activeTab.value = row.latest_run_id ? 'diagnosis' : 'info'
      await view(row)
    } else if (services.value.length === 1) {
      chosenService.value = bindingKey(services.value[0]!); fillService()
    }
  })
})
onUnmounted(() => { alive = false; stopStream(); pageController.abort() })
</script>

<template>
  <div class="incident-panel">
    <p v-if="!ready" class="notice">请先验证访问令牌。</p>
    <template v-else>
      <p v-if="error" class="error" role="alert">{{ error }}</p><p v-if="notice" class="notice success" role="status">{{ notice }}</p>
      <div class="ticket-workspace" :class="{ 'detail-open': mobileDetailOpen }">
        <section id="ticket-list" class="ticket-list" aria-labelledby="ticket-list-heading">
          <header class="list-heading">
            <h2 id="ticket-list-heading" ref="listHeading" tabindex="-1" aria-label="工单列表" title="工单列表">
              <span class="workspace-icon icon-list" aria-hidden="true"></span>
            </h2>
            <button class="secondary list-icon-button" type="button" aria-label="新建工单" title="新建工单"
              :disabled="busy || repairBusy || followupBusy" @click="newTicket($event.currentTarget)">
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12h14M12 5v14" /></svg>
            </button>
          </header>
          <p v-if="!items.length" class="empty-list hint">暂无工单。选择已登记服务或开发案例，即可创建工单。</p>
          <ul v-else class="ticket-items">
            <li v-for="row in items" :key="row.id">
              <button class="ticket-row" :class="{ selected: row.id === selected?.id }" :aria-pressed="row.id === selected?.id"
                @click="openTicket(row, $event.currentTarget)">
                <strong>{{ row.title }}</strong>
                <span class="ticket-meta">
                  <span>{{ row.service }} · v{{ row.revision }}<template v-if="row.event_id"> · 事件主单</template></span>
                  <span class="ticket-status" :data-status="row.business_status">{{ businessLabel(row) }}</span>
                </span>
              </button>
            </li>
          </ul>
          <div class="list-actions">
            <button class="secondary list-icon-button" type="button" aria-label="刷新列表" title="刷新列表" :disabled="busy || repairBusy" @click="guarded(refreshList)">
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 11a8 8 0 1 0-.9 5M20 5v6h-6" /></svg>
            </button>
            <button class="secondary list-icon-button" type="button" aria-label="上一页" title="上一页" :disabled="!offset || busy" @click="offset -= 20; guarded(refreshList)">
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19 12H5m6 6-6-6 6-6" /></svg>
            </button>
            <button class="secondary list-icon-button" type="button" aria-label="下一页" title="下一页" :disabled="items.length < 20 || busy" @click="offset += 20; guarded(refreshList)">
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12h14m-6-6 6 6-6 6" /></svg>
            </button>
          </div>
        </section>
        <section id="ticket-editor" class="ticket-editor" aria-labelledby="ticket-editor-heading">
          <header class="paper-heading" :class="{ 'ticket-heading': selected }">
            <button class="secondary mobile-back" type="button" @click="returnToList"><span aria-hidden="true">←</span> 返回工单列表</button>
            <h2 id="ticket-editor-heading" ref="editorHeading" tabindex="-1">{{ ticketHeading }}</h2>
            <p v-if="selected" class="editor-meta">
              <span class="ticket-status" :data-status="selected.business_status">{{ businessLabel(selected) }}</span>
              <span>修订 {{ selected.revision }}</span><span class="ticket-id">{{ selected.id }}</span>
              <span v-if="showDiagnosisMeta && runId" role="status">{{ runSummary }}</span>
              <span v-if="showDiagnosisMeta && result">{{ resultSummary }}</span>
            </p>
            <div v-if="selected?.event_id" class="event-link">
              <a v-if="role === 'operator'" :href="eventHref(selected, selected.event_id)">故障事件 {{ selected.event_id.slice(0, 8) }} ↗</a>
              <span v-else>事件主单</span>
              <span v-if="selected.ticket_reason">{{ reasons[selected.ticket_reason] }} · 建单修订 {{ selected.event_revision }}</span>
              <span v-if="currentEvent">{{ currentEvent.resolved_at ? '监控恢复于 ' + at(currentEvent.resolved_at)
                : '监控触发中 ' + currentEvent.active_count + '/' + currentEvent.total_count }}</span>
              <span v-if="selected.business_status === 'resolved'">人工结案于 {{ at(selected.updated_at) }}</span>
              <span v-if="eventProblem" role="alert">{{ eventProblem }}</span>
              <button v-if="role === 'operator'" class="secondary" type="button" @click="checkEvent">核对事件</button>
            </div>
            <div v-if="selected" ref="tabList" class="ticket-tabs" role="tablist" aria-label="工单详情">
              <button v-for="(tab, index) in tabs" :id="`ticket-${tab.id}-tab`" :key="tab.id" type="button"
                role="tab" :aria-controls="`ticket-${tab.id}-panel`" :aria-selected="activeTab === tab.id"
                :tabindex="activeTab === tab.id ? 0 : -1" @click="activeTab = tab.id" @keydown="handleTabKey($event, index)">
                {{ tab.label }}
              </button>
            </div>
          </header>
          <p v-if="!selected && !creating" class="paper-body hint ticket-empty">选择工单查看详情，或点击加号新建工单。</p>
          <form v-else v-show="activeTab === 'info'" id="ticket-info-panel" class="paper-body"
            :role="selected ? 'tabpanel' : undefined" :aria-labelledby="selected ? 'ticket-info-tab' : undefined"
            :tabindex="selected ? 0 : undefined" @submit.prevent="persist">
            <fieldset :disabled="locked || busy">
              <div class="binding-fields">
                <div class="grid binding-grid">
                  <label>核查目的
                    <select v-model="form.purpose" @change="paidAuthorized = false">
                      <option value="status_check">状态核查（观测与覆盖范围）</option>
                      <option value="diagnosis">故障诊断（原因与处理建议）</option>
                    </select>
                  </label>
                  <label>已登记服务
                    <select v-model="chosenService" :disabled="!!selected?.event_id" @change="fillService">
                      <option value="">请选择真实服务</option>
                      <option v-for="service in services" :key="bindingKey(service)" :value="bindingKey(service)">{{ service.service }} · {{ service.environment }} · {{ service.service_version }}</option>
                    </select>
                  </label>
                  <label>开发案例
                    <select v-model="chosenDemo" :disabled="!!selected?.event_id" @change="fillDemo">
                      <option value="">真实服务 / 自由工单</option>
                      <option v-for="demo in demos" :key="demo.case_id" :value="demo.case_id">{{ demo.case_id }} · {{ demo.fields.title }}（合成）</option>
                    </select>
                  </label>
                </div>
                <p v-if="selected?.event_id" class="hint">服务、环境与版本由故障事件绑定。仍可按工单状态修订症状与观测时间。</p>
                <p v-if="!services.length" class="hint">当前身份没有可见服务。请核对服务登记、用户名大小写，并重启后端加载配置。</p>
                <p v-if="selectedBinding" class="hint">可用指标：{{ selectedBinding.metrics.map(metric => `${metric.name} (${metric.unit})`).join('、') || '暂无登记指标' }}</p>
              </div>
              <div class="grid">
                <label>标题<input v-model="form.title" maxlength="160" required /></label>
                <label>服务<input v-model="form.service" maxlength="80" required readonly /></label>
                <label>环境<select v-model="form.environment" :disabled="!!selected?.event_id"><option>staging</option><option>production</option></select></label>
                <label>服务版本<input v-model="form.service_version" maxlength="40" required readonly /></label>
                <label>观测开始（本地时间）<input type="datetime-local" step="1" :value="localTime(form.start)" @input="setTime('start', $event)" required /></label>
                <label>观测结束（最长24小时）<input type="datetime-local" step="1" :value="localTime(form.end)" @input="setTime('end', $event)" required /></label>
                <label>发生时间（窗口内）<input type="datetime-local" step="1" :value="localTime(form.occurred_at)" @input="setTime('occurred_at', $event)" required /></label>
                <label>报告严重程度<select v-model="form.reported_severity"><option v-for="level in ['unknown','low','medium','high','critical']" :key="level">{{ level }}</option></select></label>
              </div>
              <div v-if="!form.demo_case_id" class="actions window-actions">
                <span class="hint">快速设置窗口</span>
                <button class="secondary" type="button" @click="setWindow(15)">最近15分钟</button>
                <button class="secondary" type="button" @click="setWindow(60)">最近1小时</button>
                <button class="secondary" type="button" @click="setWindow(1440)">最近24小时</button>
              </div>
              <label>症状 / 需要核查的问题<textarea v-model="form.symptoms" rows="4" maxlength="2000" required /></label>
              <label>影响范围<textarea v-model="form.impact" rows="2" maxlength="500" placeholder="没有确认影响时，可以留空" /></label>
              <button class="primary" type="submit" :disabled="!validForm">{{ selected ? '保存修订' : '创建工单' }}</button>
            </fieldset>
            <p class="hint form-note">真实服务使用已登记的数据源。开发案例使用合成观测，服务和时间必须匹配案例。创建工单不会调用模型。</p>
          </form>

          <div v-if="selected" v-show="activeTab === 'diagnosis'" id="ticket-diagnosis-panel" class="paper-body diagnosis-body"
            role="tabpanel" aria-labelledby="ticket-diagnosis-tab" tabindex="0">
            <template v-if="result">
              <p v-if="result.incident_snapshot && result.incident_snapshot.revision !== selected.revision" class="notice">
                此报告对应工单修订 {{ result.incident_snapshot.revision }}，当前为修订 {{ selected.revision }}。
              </p>
              <ReportView :text="result.final" :snapshot="result.event_snapshot" :current-event="currentEvent" :evidence-ids="result.evidence?.map(item => item.evidence_id)" tinted />
              <p class="hint">诊断完成不等于工单解决。人工确认前请核对原始引用。</p>
              <p v-for="gap in result.output?.missing_information || []" :key="gap">缺口：{{ gap }}</p>
              <p v-if="result.output?.escalation_team">建议升级至：{{ result.output.escalation_team }}</p>
            </template>
            <details v-if="result || events.length" :key="selected.id" class="diagnosis-records" :open="runStatus === 'running'">
              <summary>证据原文与运行记录</summary>
              <template v-if="result">
                <details v-for="e in result.evidence || []" :key="e.evidence_id"><summary>{{ e.kind }} · {{ e.evidence_id }}</summary>
                  <p>{{ e.locator }} · 数据版本 {{ e.data_version }}</p><p>{{ e.excerpt }}</p><pre>{{ JSON.stringify(e.payload, null, 2) }}</pre><small>SHA256 {{ e.hash }}</small>
                </details>
                <details><summary>报告原文与运行统计</summary>
                  <p>模型 {{ result.run_summary.model_calls || 0 }} 次 · 工具 {{ result.run_summary.tool_calls || 0 }} 次 · 停止原因 {{ result.run_summary.termination_reason }}</p>
                  <pre>{{ result.final }}</pre><pre>{{ JSON.stringify(result.run_summary, null, 2) }}</pre>
                </details>
                <details v-for="(rows, title) in { '事实与引用': result.output?.findings, '候选假设与状态': result.output?.hypotheses, '建议动作、风险与负责人': result.output?.recommended_actions, '任务结果': result.task_results, '逐项复核': result.reviews, '协作与补查': result.negotiation }" :key="title">
                  <summary>{{ title }}</summary><pre>{{ JSON.stringify(rows || [], null, 2) }}</pre>
                </details>
              </template>
              <details v-if="events.length" :open="runStatus === 'running'"><summary>角色 / 工具执行过程（{{ events.length }} 条）</summary><div class="event-log">
                <p v-for="event in events" :key="event.seq">#{{ event.seq }} · {{ event.role }} {{ event.name }} · {{ event.type }} {{ event.status }} {{ event.message }} {{ event.reason }}</p>
              </div></details>
            </details>

            <section class="diagnosis-controls" aria-labelledby="diagnosis-heading">
              <h3 id="diagnosis-heading">自主诊断</h3>
              <p class="hint">已保存目的：{{ selected.purpose === 'status_check' ? '状态核查；完成仅表示所列观测已复核，不证明服务全面正常。' : '故障诊断；分析证据支持的原因及处理建议。' }}</p>
              <p v-if="selected.event_id" class="hint">启动联合诊断时会读取当时的事件快照，最多引用 20 个成员。后续变化不会自动重跑。</p>
              <p v-if="!purposeSaved" class="notice">核查目的已修改，请先保存修订再启动。</p>
              <div class="diagnosis-action-row" :class="{ 'paid-diagnosis': showPaidOptions }">
                <div class="actions diagnosis-mode"><label>执行模式<select v-model="mode" :disabled="busy || locked || !!saved?.pending" @change="paidAuthorized = false"><option value="scripted_control_only" :disabled="!selected.demo_case_id">免费流程演示（开发案例）</option><option value="live" :disabled="!!demoIncidentId">真实模型（付费）</option></select></label>
                  <template v-if="showPaidOptions"><label>模型调用上限<input v-model.number="modelBudget" type="number" min="6" max="16" :disabled="busy || locked || !!saved?.pending" @input="paidAuthorized = false" /></label><label>工具调用上限<input v-model.number="toolBudget" type="number" min="1" max="24" :disabled="busy || locked || !!saved?.pending" @input="paidAuthorized = false" /></label></template>
                </div>
                <label v-if="showPaidOptions" class="paid-consent"><input v-model="paidAuthorized" type="checkbox" :disabled="busy || locked" />我同意按上述预算执行本次付费诊断（模型最多 {{ modelBudget }} 次，工具最多 {{ toolBudget }} 次）。</label>
                <div class="actions"><button class="primary" :disabled="busy || locked || !permittedStart" @click="start()">{{ saved?.pending ? '重试原启动请求' : mode === 'live' ? '启动付费诊断' : '启动免费演示' }}</button>
                  <button v-if="queueEnabled && role === 'operator' && !demoIncidentId && !saved?.pending" class="secondary" :disabled="busy || locked || !permittedStart" @click="start(true)">加入诊断队列</button>
                  <button class="secondary" :disabled="busy || !runId" @click="readCurrentRun">读取结果 / 事件回放</button></div>
              </div>
              <p v-if="saved?.pending" class="hint">上次启动请求结果尚未确认，重试会沿用原请求编号和预算。</p>
              <p v-if="mode === 'live' && demoIncidentId" class="hint">选择开发案例并保存工单后，即可启动免费演示。</p>
              <p v-else-if="mode === 'live'" class="hint">启动或排队执行都会使用模型额度。查看报告或回放事件不会重新发起诊断。</p>
            </section>

            <div class="ticket-follow-through">
              <FollowupPanel :current-event="currentEvent" v-show="!!result" :key="selected.id + '.followup'" view="submission" :incident="selected" :result="result"
                :disabled="busy || repairBusy" :read-only="!!demoIncidentId" :storage-key="key + '.followup.' + selected.id" :fetcher="fetcher"
                @busy="followupBusy = $event" @started="followupStarted" />
              <p v-if="selected.event_id" class="hint">事件联合诊断只读。监控恢复后仍需人工确认业务结果，结案会停止继续聚合。</p>
              <RepairPanel v-else-if="repairsEnabled" :key="selected.id" :incident="selected" :result="result" :role="role"
                :tenant-id="tenantId" :user-id="userId" :parent-busy="busy || followupBusy" :fetcher="fetcher" @busy="repairBusy = $event" />
              <section v-if="confirmable" class="incident-card">
                <header class="paper-heading">
                  <h3>人工确认解决</h3><p class="hint">请填写实际核实的原因及处理结果；确认后作为当前身份的历史经验供知识检索。</p>
                </header>
                <div class="paper-body">
                  <label>已确认原因<textarea v-model="cause" maxlength="1000" /></label><label>实际处理与验证结果<textarea v-model="resolution" maxlength="2000" /></label>
                  <div class="grid"><label>标签（逗号分隔，最多 8 个）<input v-model="labels" /></label><label>错误码（逗号分隔，最多 8 个）<input v-model="codes" /></label></div>
                  <p v-if="demoIncidentId" class="hint">演示中可以预览人工确认表单。</p>
                  <button class="primary" :disabled="!!demoIncidentId || busy || repairBusy || !cause.trim() || !resolution.trim()" @click="confirm">确认已解决并保存经验</button>
                </div>
              </section>
              <p v-else-if="selected.purpose !== 'status_check' && role !== 'operator'" class="hint">人工确认需要拥有本工单的 operator 身份。</p>
            </div>
          </div>

          <div v-if="selected" v-show="activeTab === 'evidence'" id="ticket-evidence-panel" class="paper-body"
            role="tabpanel" aria-labelledby="ticket-evidence-tab" tabindex="0">
            <GrafanaEvidence v-if="workbenchActive && activeTab === 'evidence'" :service="selected.service" :environment="selected.environment"
              :start="selected.start" :end="selected.end" :demo="!!(demoIncidentId || selected.demo_case_id)" />
          </div>

          <div v-if="selected" v-show="activeTab === 'history'" id="ticket-history-panel" class="paper-body history-body"
            role="tabpanel" aria-labelledby="ticket-history-tab" tabindex="0">
            <FollowupPanel :current-event="currentEvent" :key="selected.id + '.history'" view="history" :incident="selected" :result="result"
              :disabled="busy || repairBusy" :read-only="!!demoIncidentId" :storage-key="key + '.followup.' + selected.id" :fetcher="fetcher" />
          </div>
        </section>
      </div>
    </template>
  </div>
</template>

<style scoped>
.event-link { display: flex; align-items: center; gap: 6px 12px; flex-wrap: wrap; font-size: 13px; color: var(--muted); margin-top: 12px; }
.event-link a { color: var(--lavender-ink); font-weight: 600; text-underline-offset: 3px; }
.event-link [role=alert] { color: var(--danger); }
.event-link button { min-height: 32px; padding-block: 4px; }
.incident-panel { min-width: 0; font-size: 14px; line-height: 1.65; overflow-wrap: anywhere; }
.incident-card, .ticket-editor {
  min-width: 0;
  margin-bottom: 16px;
  border: 1px solid var(--line);
  border-radius: var(--radius);
  background: var(--surface);
}
h2 { margin: 0; font-size: 18px; font-weight: 600; line-height: 1.45; }
.diagnosis-controls h3, .ticket-follow-through h3 { margin: 0; font-size: 16px; font-weight: 600; line-height: 1.45; }
.paper-heading { padding: 17px 24px 14px; border-bottom: 1px solid var(--divider); }
.paper-heading > .hint { margin: 4px 0 0; }
.ticket-heading h2 { color: var(--heading); font-size: 19px; font-weight: 550; }
.paper-body { min-width: 0; padding: 20px 24px; }
.diagnosis-body > :first-child { margin-top: 0; }
.diagnosis-body > :last-child { margin-bottom: 0; }
.diagnosis-controls {
  margin-top: 18px;
  padding: 14px 16px;
  border: 1px solid #e1ddea;
  border-inline-start: 3px solid #b4a5df;
  border-radius: 12px;
  background: var(--surface);
}
.diagnosis-controls > :last-child { margin-bottom: 0; }
.diagnosis-action-row {
  display: flex;
  flex-wrap: wrap;
  align-items: end;
  justify-content: space-between;
  gap: 10px 14px;
}
.diagnosis-action-row .actions { margin: 0; }
.diagnosis-mode { flex: 1 1 230px; max-width: 320px; }
.diagnosis-mode label { flex: 1 1 auto; }
.paid-diagnosis .diagnosis-mode { flex-basis: 100%; max-width: none; }
.paid-diagnosis .paid-consent { width: 100%; margin: 0; }
.ticket-follow-through { display: grid; gap: 14px; margin-top: 14px; }
.ticket-follow-through .incident-card { margin-bottom: 0; }
#ticket-list, #ticket-editor { scroll-margin-top: 14px; }
.ticket-workspace { display: grid; gap: 20px; align-items: start; margin-bottom: 20px; }
.ticket-editor { margin: 0; }
.ticket-empty { margin: 0; }
.mobile-back { display: none; }
.ticket-list { min-width: 0; padding-top: 6px; }
.list-heading { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding: 0 4px; }
.list-heading h2 { display: flex; align-items: center; color: var(--heading); }
.list-heading .workspace-icon { width: 20px; height: 20px; }
.list-heading .list-icon-button { border-color: transparent; background: var(--surface-lavender); }
.list-heading .list-icon-button:hover:not(:disabled) { border-color: var(--lavender-line); }
.list-heading .list-icon-button, .list-actions .list-icon-button { width: 34px; min-height: 34px; padding: 0; }
.list-icon-button svg { width: 18px; height: 18px; fill: none; stroke: currentColor; stroke-width: 1.6; stroke-linecap: round; stroke-linejoin: round; }
.ticket-items {
  display: grid;
  gap: 4px;
  max-height: 395px;
  overflow: auto;
  margin: 12px 0 0;
  padding: 4px;
  border-block: 1px solid var(--line);
  list-style: none;
}
.ticket-items li { min-width: 0; }
.ticket-row {
  display: grid;
  gap: 4px;
  width: 100%;
  padding: 10px 12px;
  border: 0;
  border-radius: 9px;
  background: transparent;
  color: var(--ink);
  text-align: left;
  overflow-wrap: anywhere;
}
.ticket-row:hover { background: var(--surface-soft); }
.ticket-row.selected { background: var(--surface-lavender); }
.ticket-row strong { color: var(--heading); font-size: 14px; font-weight: 500; }
.ticket-meta, .editor-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 8px; color: var(--muted); font-size: 12px; }
.ticket-meta { justify-content: space-between; }
.editor-meta { margin: 7px 0 0; }
.ticket-id { font-family: ui-monospace, Consolas, monospace; }
.ticket-status {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 7px;
  border-radius: 5px;
  background: var(--surface-soft);
  color: var(--muted);
  font-size: 11px;
}
.ticket-status::before { content: ""; width: 5px; height: 5px; flex: none; border-radius: 50%; background: currentColor; }
.ticket-status[data-status="resolved"]::before { background: var(--success); }
.ticket-heading .editor-meta { gap: 4px 12px; }
.ticket-heading .ticket-status { padding: 0; background: transparent; font-size: inherit; }
.empty-list { margin: 12px 0 0; padding: 12px 4px; border-block: 1px solid var(--line); }
.list-actions { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 12px; padding: 0 4px; }
.list-actions button, .window-actions button {
  min-height: 32px;
  padding: 5px 8px;
  border-color: transparent;
  background: transparent;
  color: var(--muted);
  font-size: 12px;
}
.list-actions button:hover:not(:disabled), .window-actions button:hover:not(:disabled) {
  border-color: transparent;
  background: var(--surface-lavender);
  color: var(--action);
}

.ticket-tabs { display: flex; flex-wrap: wrap; gap: 6px 12px; margin: 12px 0 -14px; }
.ticket-tabs button {
  min-height: 39px;
  padding: 4px 8px;
  border: 0;
  border-bottom: 2px solid transparent;
  background: transparent;
  color: var(--muted);
  font-size: 13px;
  font-weight: 500;
}
.ticket-tabs button:hover { color: var(--ink); }
.ticket-tabs button[aria-selected="true"] { border-bottom-color: var(--lavender-ink); color: var(--lavender-ink); }
.grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px 14px; margin-bottom: 14px; }
.binding-fields {
  margin-bottom: 18px;
  padding: 15px 16px;
  border-inline-start: 2px solid var(--lavender-line);
  border-radius: 10px;
  background: var(--surface-lavender);
}
.binding-grid { grid-template-columns: repeat(auto-fit, minmax(min(100%, 174px), 1fr)); margin: 0; }
.binding-fields p { margin: 9px 0 0; }
label { display: flex; min-width: 0; flex-direction: column; gap: 6px; margin-bottom: 13px; color: var(--muted); font-size: 13px; }
.grid label, .actions label { margin: 0; }
input:not([type="checkbox"]), select, textarea { width: 100%; min-height: 39px; font-size: 13px; }
fieldset { min-width: 0; margin: 0; padding: 0; border: 0; }
.actions { display: flex; flex-wrap: wrap; align-items: end; gap: 9px; margin-bottom: 12px; }
.actions label { flex: 0 1 auto; }
.window-actions { align-items: center; }
.hint, small { color: var(--muted); font-size: 12px; }
.form-note { margin: 14px 0 0; }

.error, .notice { padding: 10px 12px; border: 1px solid var(--line); border-radius: 8px; font-size: 13px; }
.error { border-color: var(--danger-line); background: var(--danger-bg); color: var(--danger); }
.notice { background: var(--surface-lavender); color: var(--ink); }
.notice.success { background: var(--success-bg); color: var(--success); }
pre, .event-log { padding: 12px; border-radius: 7px; background: var(--surface-soft); font-size: 13px; }
pre { max-height: 480px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; }
details { margin: 12px 0; padding-top: 10px; border-top: 1px solid var(--divider); }
summary { cursor: pointer; color: var(--ink); font-size: 13px; font-weight: 550; }
summary::marker { color: var(--muted); }
.diagnosis-records { margin: 14px 0 0; padding: 0; }
.diagnosis-records > summary { min-height: 44px; padding-block: 11px; color: var(--heading); }
.diagnosis-records > details { margin: 0 0 8px 14px; padding-top: 8px; }
.event-log { max-height: 230px; overflow: auto; margin-top: 10px; }
.event-log p { margin: 0 0 6px; }
.event-log p:last-child { margin-bottom: 0; }
.paid-consent {
  flex-direction: row;
  align-items: flex-start;
  gap: 9px;
  padding: 12px;
  border: 1px solid var(--line);
  border-radius: 8px;
  background: var(--surface-soft);
  color: var(--ink);
  line-height: 1.6;
}
.paid-consent input { width: 17px; height: 17px; margin: 2px 0 0; flex-shrink: 0; }

@media (min-width: 1050px) {
  .ticket-workspace { grid-template-columns: clamp(230px, 21vw, 280px) minmax(0, 1fr); }
}
@media (max-width: 760px) {
  .ticket-workspace:not(.detail-open) .ticket-editor,
  .ticket-workspace.detail-open .ticket-list { display: none; }
  .mobile-back { display: inline-flex; min-height: 44px; margin-bottom: 10px; }
  .ticket-tabs button { min-height: 44px; }
}
@media (max-width: 600px) {
  .paper-heading { padding: 14px 16px 12px; }
  .paper-body { padding: 16px; }
  .diagnosis-mode { flex-basis: 100%; max-width: none; }
  .binding-fields { padding: 12px 14px; }
  .ticket-tabs { margin-bottom: -12px; }
  .window-actions button { min-height: 44px; }
  .list-heading .list-icon-button, .list-actions .list-icon-button { width: 44px; min-height: 44px; }
  .grid { grid-template-columns: minmax(0, 1fr); }
  .actions label { flex-basis: 100%; }
  .window-actions > span { width: 100%; }
  .ticket-items { max-height: 265px; }
}
</style>

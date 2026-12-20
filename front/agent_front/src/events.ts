import { onMounted, onUnmounted } from 'vue'

export type Fetcher = (url: string, options?: RequestInit) => Promise<Response>
export type Scope = { service: string; environment: string }
export const levels = { critical: '紧急', high: '高', medium: '中', low: '低', unknown: '未知' }
export const deliveries = { none: '未建单', pending: '待派发', running: '回执待确认', completed: '已建单', failed: '派发失败' }
export const tickets = { open: '待处理', investigating: '调查中', awaiting_confirmation: '待核查', resolved: '已结案' }
export const reasons = {
  critical: '紧急告警立即建单', high: '高等级告警立即建单', unknown: '等级未知，保守建单',
  immediate: '首报即建单', threshold: '活动实例达到阈值', expiry: '窗口到期仍有活动告警', manual: '值班员人工提单',
}
export const modes = { immediate: '立即建单', threshold: '按活动实例数建单', record_only: '仅记录' }
export const activity = {
  member_added: '加入告警', member_resolved: '成员恢复', member_excluded: '未纳入分组', severity_changed: '等级变化',
  ticket_requested: '申请建单', ticket_delivered: '确认建单', ticket_failed: '派发失败', ticket_retried: '重试原任务',
  sealed: '停止聚合', misgrouped: '标记误合并',
}
export const notes: Record<string, string> = {
  ...reasons, first_firing: '首次触发', policy_match: '符合关联策略', manual: '人工操作',
  resolved: '监控已恢复', policy_disabled: '原策略停用或变更', expired: '窗口已到期', window_expired: '窗口已到期',
  misgrouped: '人工标记误合并', source_time_outside_window: '触发时间超出关联窗口', delivered: '已收到回执',
}
export type TicketReason = keyof typeof reasons
export type PolicyMode = keyof typeof modes
type Level = keyof typeof levels
type State = 'firing' | 'resolved'
export type EventSummary = Scope & {
  service_version: string; event_id: string; revision: number; policy: string; policy_revision: number
  active_count: number; total_count: number; status: State; severity: Level; peak_severity: Level
  opened_at: string; updated_at: string; accept_until: string; resolved_at: string | null
  sealed_at: string | null; seal_reason: string | null; dispatch: keyof typeof deliveries
  job_id: string | null; incident_id: string | null; business_status: keyof typeof tickets | null
  ticket_reason: TicketReason | null; last_error?: string
}
export type EventDetail = EventSummary & {
  primary_alert_id: string; trigger_alert_id: string | null; observed_at: string; event_revision: number | null
  policy_snapshot: { rules: string[]; ticket_mode: PolicyMode; window_seconds: number; min_active_instances?: number }
}
export type Snapshot = Pick<EventDetail, 'service' | 'environment' | 'event_id' | 'revision' | 'observed_at'
  | 'active_count' | 'total_count' | 'peak_severity'> & { omitted_count: number }
export type Member = {
  event_id: string; alert_id: string; alertname: string; fingerprint: string; status: State; severity: Level
  starts_at: string; ends_at: string | null; joined_at: string; join_reason: 'first_firing' | 'policy_match'
}
export type Entry = {
  event_id: string; seq: number; revision: number; action: keyof typeof activity; actor: string | null; reason: string
  occurred_at: string; received_at: string; alert_id: string | null; job_id: string | null
}
export type Page<T> = { items: T[]; next: number | string | null }
export const eventPath = '#/events'
export const scopeParams = ({ service, environment }: Scope) => new URLSearchParams({ service, environment })
export function eventHref(scope: Scope, id?: string) {
  const params = scopeParams(scope)
  if (id) params.set('id', id)
  return eventPath + '?' + params
}
export const validId = (id: string) => /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(id)
const clock = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'medium', hour12: false })
export const at = (time: string) => clock.format(new Date(time))
export const zone = clock.resolvedOptions().timeZone
export function decision(reason: TicketReason | null | undefined, mode: PolicyMode, active: number, minimum?: number | null) {
  if (reason) return reasons[reason]
  if (mode === 'record_only') return '仅记录，可人工提单'
  if (mode === 'threshold') return !active ? '未达阈值，已全部恢复' : '观察中，活动实例 ' + active + '/' + minimum
  return '等待建单确认'
}
const explanations: Record<string, string> = {
  EVENT_SCOPE_DENIED: '当前身份无权查看这个范围，请核对登记。',
  EVENT_NOT_FOUND: '找不到可访问的事件，请核对服务与环境。',
  EVENT_REVISION_CONFLICT: '事件修订已变化，请刷新详情后重新核对。',
  EVENT_UPSTREAM_UNAVAILABLE: '事件服务暂不可用，请稍后刷新。',
  EVENT_LINK_MISMATCH: '派发与工单的关联不一致，请核对两库记录。',
  EVENT_RESPONSE_INVALID: '事件数据不完整，请刷新并核对接收器。',
  EVENT_SCOPE_IMMUTABLE: '事件已绑定服务、环境与版本，不能修改关联范围。',
  EVENT_LINK_OR_REVISION_CHANGED: '工单修订或关联已更新，请重新打开工单。',
  DELIVERY_NOT_CONFIRMED: '建单回执待确认，请在事件中核对派发状态。',
  EVENT_RECOVERED: '全部成员已恢复', EVENT_NOT_AUTHORIZED: '成员规则或等级超出同一授权范围',
  EVENT_SIGNALS_ONLY: '仅有告警信号，缺少独立观测', EVENT_REPAIR_BLOCKED: '事件工单仅允许只读调查。',
}
export const explain = (code: string) => Object.hasOwn(explanations, code) ? explanations[code]! : code

export async function requestEvent<T>(fetcher: Fetcher, scope: Scope, path: string, signal: AbortSignal,
  filters: Record<string, string> = {}, body?: object): Promise<T> {
  const params = scopeParams(scope)
  for (const [key, value] of Object.entries(filters)) if (value) params.set(key, value)
  const controller = new AbortController()
  const cancel = () => controller.abort()
  signal.addEventListener('abort', cancel, { once: true })
  const timer = window.setTimeout(cancel, 10000)
  try {
    const response = await fetcher('/api/v1/events' + path + '?' + params, {
      signal: controller.signal, cache: 'no-store',
      ...(body && { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
    })
    if (!response.ok) {
      const data = await response.json().catch(() => ({}))
      const code = typeof data.detail === 'string' ? data.detail : ''
      const fallback = response.status === 403 ? explanations.EVENT_SCOPE_DENIED
        : response.status === 409 ? explanations.EVENT_REVISION_CONFLICT
          : response.status === 422 ? '事件编号、筛选条件或原因无效，请检查输入。' : explanations.EVENT_UPSTREAM_UNAVAILABLE
      throw new Error(Object.hasOwn(explanations, code) ? explain(code) : fallback)
    }
    return await response.json() as T
  } catch (error) {
    if (controller.signal.aborted) throw new Error('事件查询超时，请检查网络后刷新。')
    if (error instanceof TypeError || error instanceof SyntaxError) throw new Error('无法读取事件，请检查网络与接收器。')
    throw error
  } finally {
    signal.removeEventListener('abort', cancel)
    window.clearTimeout(timer)
  }
}

export function visibleRefresh(refresh: () => void, delay = 30000) {
  let timer = 0
  const whenVisible = () => { if (!document.hidden) refresh() }
  onMounted(() => {
    document.addEventListener('visibilitychange', whenVisible)
    timer = window.setInterval(whenVisible, delay)
  })
  onUnmounted(() => {
    document.removeEventListener('visibilitychange', whenVisible)
    window.clearInterval(timer)
  })
}

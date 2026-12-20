<script setup lang="ts">
import { onUnmounted, ref, watch } from 'vue'
import EventPager from './EventPager.vue'
import { activity, at, levels, notes, requestEvent, zone, type Entry, type EventDetail, type Fetcher, type Member, type Page } from './events'

const props = defineProps<{ fetcher: Fetcher; detail: EventDetail; refresh: number }>()
const tab = ref<'alerts' | 'timeline'>('alerts')
const pages = ref({ alerts: [] as string[], timeline: [] as string[] })
const history = ref<Page<Member | Entry>>()
const error = ref(''), loading = ref(false)
let controller: AbortController | undefined
function describe(row: Entry) {
  if (row.actor) return row.reason
  if (row.action === 'severity_changed') return levels[row.reason as keyof typeof levels] || row.reason
  if (row.reason.startsWith('source_window:')) return '触发时间超出关联窗口，独立处理实例 ' + row.reason.slice(14)
  return Object.hasOwn(notes, row.reason) ? notes[row.reason] : row.reason
}

async function load(cursors: string[]) {
  controller?.abort()
  const request = controller = new AbortController()
  pages.value[tab.value] = cursors
  loading.value = true
  error.value = ''
  history.value = undefined
  const detail = props.detail
  try {
    const result = await requestEvent<Page<Member | Entry>>(props.fetcher, detail, '/' + detail.event_id + '/' + tab.value,
      request.signal, { after: cursors.at(-1) || '' })
    if (!request.signal.aborted) history.value = result
  } catch (e) {
    if (!request.signal.aborted) error.value = e instanceof Error ? e.message : '暂时无法读取记录。'
  } finally {
    if (!request.signal.aborted) loading.value = false
  }
}
watch([tab, () => props.detail.revision, () => props.refresh], () => load(pages.value[tab.value]), { immediate: true })
onUnmounted(() => controller?.abort())
</script>

<template>
  <section class="history" :aria-label="tab === 'alerts' ? '事件成员' : '事件时间线'" :aria-busy="loading">
    <div class="switch">
      <button type="button" :aria-pressed="tab === 'alerts'" @click="tab = 'alerts'">成员告警 · {{ detail.total_count }}</button>
      <button type="button" :aria-pressed="tab === 'timeline'" @click="tab = 'timeline'">事件时间线</button>
    </div>
    <EventPager :history="pages[tab]" :next="history?.next ?? null" :busy="loading" @turn="load">
      {{ tab === 'alerts' ? '按加入顺序' : '按记录顺序' }} · {{ zone }}
    </EventPager>
    <p v-if="loading" role="status">正在读取{{ tab === 'alerts' ? '成员' : '时间线' }}…</p>
    <p v-else-if="error" role="alert">{{ error }} <button class="secondary" @click="load(pages[tab])">重试读取</button></p>
    <p v-else-if="!history?.items.length" role="status">本页暂无记录。</p>
    <ol v-else>
      <li v-for="row in history.items" :key="'seq' in row ? row.seq : row.alert_id">
        <template v-if="'seq' in row">
          <div class="line">
            <span class="mark">#{{ row.seq }}</span><b>{{ activity[row.action] }}</b>
            <span>修订 {{ row.revision }}</span><span>操作人 {{ row.actor || '系统' }}</span>
          </div>
          <div>{{ describe(row) }}</div>
          <div class="line"><span>发生 {{ at(row.occurred_at) }}</span><span>接收 {{ at(row.received_at) }}</span></div>
          <div class="line"><span v-if="row.alert_id">实例 <code>{{ row.alert_id }}</code></span>
            <span v-if="row.job_id">派发 <code>{{ row.job_id }}</code></span></div>
        </template>
        <template v-else>
          <div class="line">
            <span v-if="row.alert_id === detail.primary_alert_id" class="mark">主告警</span>
            <span v-if="row.alert_id === detail.trigger_alert_id" class="mark">建单锚点</span>
            <b>{{ row.alertname }}</b>
            <b :class="row.status">{{ row.status === 'firing' ? '触发中' : '监控已恢复' }}</b>
            <span>等级 {{ levels[row.severity] }}</span><span>{{ notes[row.join_reason] }}</span>
          </div>
          <div class="line"><span>触发 {{ at(row.starts_at) }}</span><span v-if="row.ends_at">恢复 {{ at(row.ends_at) }}</span>
            <span>加入 {{ at(row.joined_at) }}</span></div>
          <div class="line"><span>实例 <code>{{ row.alert_id }}</code></span>
            <span>指纹 <code>{{ row.fingerprint }}</code></span></div>
          <details><summary>原始时间</summary><code>{{ row.starts_at }}{{ row.ends_at ? ' 至 ' + row.ends_at : '' }}</code></details>
        </template>
      </li>
    </ol>
    <EventPager v-if="history && history.items.length > 5" :history="pages[tab]" :next="history.next" :busy="loading" @turn="load" />
  </section>
</template>

<style scoped>
.switch { display: flex; padding-inline: 22px; gap: 20px; border-top: 1px solid var(--divider); }
.switch button { padding: 14px 0 11px; background: none; color: var(--muted); border: 0; border-bottom: 3px solid transparent; }
.switch button[aria-pressed=true] { color: var(--action); font-weight: 600; border-color: var(--lavender-ink); }
ol, p { list-style: none; padding: 0; margin: 0; }
li, p { padding: 16px 22px; }
li { display: grid; gap: 4px; border-bottom: 1px solid var(--divider); }
.line { display: flex; flex-wrap: wrap; gap: 4px 18px; align-items: baseline; }
.line:empty { display: none; }
.line > *, details { min-width: 0; }
b { color: var(--ink); font-size: 14px; }
.mark { background: var(--surface-lavender); color: var(--lavender-ink); font-weight: 600; border-radius: 5px; padding: 2px 7px; }
code, details { font-size: 12px; }
summary { cursor: pointer; }
.firing, p[role=alert] { color: var(--danger); }
.resolved { color: var(--success); }
@media (max-width: 530px) { li, p, .switch { padding-inline: 14px; } }
</style>

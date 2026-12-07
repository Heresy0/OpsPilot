<script setup lang="ts">
import { computed } from 'vue'
import { grafanaEmbedAddress, grafanaWorkerService, parseGrafanaEmbedUrl } from './grafana'

const props = defineProps<{
  service: string
  environment: string
  start: string
  end: string
  demo?: boolean
}>()

const panels = [
  { id: 1, title: '活跃索引 Worker' },
  { id: 3, title: '索引任务状态' },
]
const formatter = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'medium' })

type Evidence = { message: string } | { windowLabel: string; panels: { id: number; title: string; href: string }[] }

const evidence = computed<Evidence>(() => {
  if (props.demo) return { message: '演示工单使用模拟数据。' }
  if (props.service !== grafanaWorkerService) return { message: '此服务暂无已登记的 Grafana 面板。' }
  const environment = props.environment
  if (environment !== 'staging' && environment !== 'production') return { message: '此环境暂无已登记的 Grafana 面板。' }
  const address = grafanaEmbedAddress(environment)
  if (!address) return { message: '当前环境尚未配置 Grafana 嵌入地址。' }
  const baseUrl = parseGrafanaEmbedUrl(address)
  if (!baseUrl) return { message: '当前环境的 Grafana 嵌入地址无效，请检查配置。' }

  const timezone = /(?:Z|[+-]\d{2}:?\d{2})$/i
  const from = Date.parse(props.start)
  const to = Date.parse(props.end)
  if (!timezone.test(props.start) || !timezone.test(props.end) || !Number.isFinite(from) || !Number.isFinite(to) || from >= to) {
    return { message: '工单故障时间范围无效，请核对已保存的开始和结束时间。' }
  }

  const panelPrefix = baseUrl.searchParams.get('panelId')?.startsWith('panel-') ? 'panel-' : ''
  return {
    windowLabel: formatter.formatRange(from, to),
    panels: panels.map(panel => {
      const url = new URL(baseUrl)
      url.searchParams.set('panelId', `${panelPrefix}${panel.id}`)
      url.searchParams.set('from', String(from))
      url.searchParams.set('to', String(to))
      return { ...panel, href: url.href }
    }),
  }
})
</script>

<template>
  <p v-if="'message' in evidence" class="grafana-note">{{ evidence.message }}</p>
  <div v-else>
    <p class="grafana-note">{{ environment === 'production' ? '生产' : '预发' }} · 故障窗口（本地时间） {{ evidence.windowLabel }}</p>
    <div class="grafana-grid">
      <section v-for="panel in evidence.panels" :key="panel.id" class="grafana-card">
        <header>
          <h3>{{ panel.title }}</h3>
          <a :href="panel.href" :aria-label="`在 Grafana 打开${panel.title}（新窗口）`" target="_blank" rel="noopener noreferrer">在 Grafana 打开</a>
        </header>
        <iframe :src="panel.href" :title="panel.title" loading="lazy" referrerpolicy="no-referrer" />
      </section>
    </div>
  </div>
</template>

<style scoped>
.grafana-note { margin: 0 0 10px; color: var(--muted); font-size: 13px; }
.grafana-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 19rem), 1fr)); gap: 12px; }
.grafana-card { overflow: hidden; border: 1px solid var(--line); border-radius: var(--radius); }
.grafana-card header { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 3px 10px; padding: 10px 12px; }
.grafana-card h3 { margin: 0; color: var(--heading); font-size: 14px; }
.grafana-card a { color: var(--lavender-ink); font-size: 12px; }
.grafana-card iframe { display: block; width: 100%; height: clamp(250px, 42vh, 340px); border: 0; background: var(--surface-soft); }
</style>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { grafanaDashboardUrl, grafanaEnvironments, grafanaWorkerService } from './grafana'

const props = defineProps<{ catalog?: { service: string; environment: string }[] | null }>()

type Environment = (typeof grafanaEnvironments)[number]['id']
const preferredEnvironment = ref<Environment>()
const dashboards = computed(() => grafanaEnvironments.flatMap(({ id, label }) => {
  if (!props.catalog?.some(service => service.service === grafanaWorkerService && service.environment === id)) return []
  const url = grafanaDashboardUrl(id)
  return url ? [{ id, label, href: url.href }] : []
}))
const dashboard = computed(() => dashboards.value.find(item => item.id === preferredEnvironment.value) ?? dashboards.value[0])
const selectedEnvironment = computed({
  get: () => dashboard.value?.id,
  set: id => { preferredEnvironment.value = id },
})
</script>

<template>
  <section class="grafana-dashboard" aria-label="Grafana 监控看板">
    <template v-if="dashboard">
      <div class="dashboard-toolbar">
        <label v-if="dashboards.length > 1" class="dashboard-environment">
          环境
          <select v-model="selectedEnvironment">
            <option v-for="item in dashboards" :key="item.id" :value="item.id">{{ item.label }}</option>
          </select>
        </label>
        <p v-else class="dashboard-environment">环境 {{ dashboard.label }}</p>
        <a class="dashboard-link" :href="dashboard.href" target="_blank" rel="noopener noreferrer">在 Grafana 中打开</a>
      </div>
      <iframe :src="dashboard.href" :title="`Grafana 监控看板（${dashboard.label}）`" referrerpolicy="no-referrer" />
    </template>
    <p v-else class="dashboard-status" role="status">
      {{ catalog === undefined ? '正在读取可访问的服务…' : catalog === null ? '服务目录暂不可用。' : '暂无可访问的 Grafana 看板。' }}
    </p>
  </section>
</template>

<style scoped>
.grafana-dashboard {
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: var(--radius);
  background: var(--surface);
}
.dashboard-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 16px;
  padding: 10px 14px;
  border-bottom: 1px solid var(--divider);
}
.dashboard-environment {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0;
  color: var(--muted);
  font-size: 13px;
}
.dashboard-environment select { width: auto; }
.dashboard-link { color: var(--lavender-ink); font-size: 13px; }
.dashboard-status { margin: 0; padding: 16px; color: var(--muted); }
.grafana-dashboard iframe {
  display: block;
  width: 100%;
  height: clamp(430px, 76dvh, 1100px);
  border: 0;
  background: var(--surface-soft);
}
</style>

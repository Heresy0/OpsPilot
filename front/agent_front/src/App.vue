<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import GrafanaDashboard from './GrafanaDashboard.vue'
import AlertPanel from './AlertPanel.vue'
import EventPanel from './EventPanel.vue'
import { eventPath } from './events'
import OperationsPanel from './OperationsPanel.vue'
import IncidentPanel from './IncidentPanel.vue'
import RunbookPanel from './RunbookPanel.vue'
import opsPilotMark from './assets/opspilot.png'

type Identity = { tenant_id: string; user_id: string; role: string; repairs_enabled?: boolean }
type NavigationLink = { href: string; label: string; icon: string }
type RegisteredService = { service: string; environment: string; alerts_enabled?: boolean }
type DemoOptions = {
  fetcher: typeof fetch
  token: string
  incidentId: string
}
const props = defineProps<{ demo?: DemoOptions }>()
const request = props.demo?.fetcher ?? window.fetch.bind(window)
const serviceCatalog = ref<RegisteredService[] | null>()
const incidentPanel = ref<InstanceType<typeof IncidentPanel> | null>(null)
const registeredSystems = computed(() => {
  const systems = new Map<string, Set<string>>()
  for (const { service, environment } of serviceCatalog.value ?? []) {
    const environments = systems.get(service) ?? new Set<string>()
    environments.add(environment)
    systems.set(service, environments)
  }
  return systems
})
const catalogSummary = computed(() => {
  if (serviceCatalog.value === undefined) return '正在读取…'
  if (serviceCatalog.value === null) return '暂不可用'
  return `${registeredSystems.value.size} 个系统`
})
const draftToken = ref(''), token = ref(''), identity = ref<Identity | null>(null)
const authenticating = ref(false), error = ref(''), health = ref('检查中'), identityVersion = ref(0)
const accessTokenInput = ref<HTMLInputElement | null>(null)
const workspaceHeading = ref<HTMLHeadingElement | null>(null)
const mainContent = ref<HTMLElement | null>(null)
const routeHash = ref(window.location.hash)
const workbenchLink: NavigationLink = {
  href: '#/incidents',
  label: 'Incidents',
  icon: 'diagnose',
}
const runbookLink: NavigationLink = { href: '#/runbooks', label: 'Runbooks', icon: 'book' }
const monitoringLink: NavigationLink = { href: '#/monitoring', label: 'Grafana 监控', icon: 'gauge' }
const alertLink: NavigationLink = { href: '#/alerts', label: '告警中心', icon: 'bell' }
const eventLink: NavigationLink = { href: eventPath, label: '故障事件', icon: 'events' }
const opsLink: NavigationLink = { href: '#/operations', label: '服务与诊断队列', icon: 'server' }
const connectionLink: NavigationLink = { href: '#access-token', label: '连接工作台', icon: 'lock' }
const isOperator = computed(() => identity.value?.role === 'operator')
const navigation = computed(() => {
  if (!identity.value) return [connectionLink]
  const links = [workbenchLink]
  if (!props.demo && isOperator.value) links.push(alertLink, eventLink, opsLink)
  if (!props.demo) links.push(monitoringLink)
  if (isOperator.value) links.push(runbookLink)
  return links
})
const pagePath = (hash: string) => hash.startsWith(eventPath + '?') ? eventPath : hash
const currentLink = computed(() => navigation.value.find(link => link.href === pagePath(routeHash.value)) ?? navigation.value[0]!)
const showingIncidents = computed(() => currentLink.value === workbenchLink)
const showingRunbooks = computed(() => currentLink.value === runbookLink)
const pageIcon = computed(() => currentLink.value === connectionLink ? workbenchLink.icon : currentLink.value.icon)
const syncNavigation = () => {
  const requested = window.location.hash
  const hash = requested === '#runbook-library' ? runbookLink.href : requested
  const restricted = hash === runbookLink.href || hash === alertLink.href || hash === opsLink.href || pagePath(hash) === eventPath
  const destination = restricted && identity.value && !isOperator.value ? workbenchLink.href : hash
  if (destination !== requested) window.history.replaceState(null, '', destination)
  routeHash.value = destination
}
const openAlertIncident = (id: string) => {
  if (!incidentPanel.value?.canOpen) return
  window.location.hash = workbenchLink.href
  syncNavigation()
  void incidentPanel.value.openById(id)
}
watch(currentLink, (_current, previous) => {
  if (!identity.value || previous === connectionLink) return
  workspaceHeading.value?.focus({ preventScroll: true })
  window.scrollTo(0, 0)
}, { flush: 'post' })
const focusAccessToken = (event: MouseEvent) => {
  event.preventDefault()
  accessTokenInput.value?.focus()
}
const authController = new AbortController()
const disconnect = () => {
  identity.value = null
  token.value = ''
  draftToken.value = ''
  serviceCatalog.value = undefined
  identityVersion.value++
}
const switchIdentity = async () => {
  disconnect()
  if (props.demo) draftToken.value = props.demo.token
  await nextTick()
  if (props.demo) workspaceHeading.value?.focus()
  else accessTokenInput.value?.focus()
}
const authenticate = async (focusWorkspace = true) => {
  if (authenticating.value) return
  const candidate = draftToken.value.trim().replace(/^Bearer\s+/i, '')
  if (!candidate) { error.value = '请填写本项目的访问令牌。'; return }
  authenticating.value = true; error.value = ''; identity.value = null; token.value = ''; identityVersion.value++
  serviceCatalog.value = undefined
  try {
    const response = await request('/api/v1/auth/me', {
      headers: { Authorization: `Bearer ${candidate}` }, signal: authController.signal,
    })
    if (!response.ok) {
      const data = await response.json().catch(() => ({}))
      throw new Error(typeof data.detail === 'string' ? data.detail : `身份验证失败（${response.status}）`)
    }
    identity.value = await response.json()
    token.value = candidate; draftToken.value = ''
    syncNavigation()
    if (focusWorkspace) {
      await nextTick()
      workspaceHeading.value?.focus()
    }
  } catch (e) {
    if (!authController.signal.aborted) error.value = e instanceof Error ? e.message : '无法连接后端'
  } finally { authenticating.value = false }
}
const authenticatedFetch = async (url: string, options: RequestInit = {}) => {
  const requestIdentity = identityVersion.value
  const headers = new Headers(options.headers)
  headers.set('Authorization', `Bearer ${token.value}`)
  const response = await request(url, { ...options, headers })
  if (response.status === 401 && requestIdentity === identityVersion.value) {
    disconnect()
    error.value = '访问令牌失效，请重新验证身份。'
  }
  return response
}
onMounted(async () => {
  window.addEventListener('hashchange', syncNavigation)
  syncNavigation()
  if (props.demo) {
    draftToken.value = props.demo.token
    await authenticate(false)
    return
  }
  try {
    const response = await request('/health', { signal: authController.signal })
    health.value = response.ok ? '后端已连接' : '后端未就绪'
  } catch { health.value = '后端未连接' }
})
onUnmounted(() => {
  authController.abort()
  window.removeEventListener('hashchange', syncNavigation)
})
</script>

<template>
  <a class="skip-link" href="#main-content" @click.prevent="mainContent?.focus()">跳至主要内容</a>
  <div class="workspace-shell">
    <aside class="sidebar">
      <div class="brand">
        <img class="brand-icon" :src="opsPilotMark" alt="" width="38" height="38" />
        <div><strong>OpsPilot</strong><small>故障工作台</small></div>
      </div>
      <details v-if="identity" :key="identityVersion" class="workspace-identity workspace-systems">
        <summary>
          <span class="identity-icon" aria-hidden="true"><span class="workspace-icon icon-server"></span></span>
          <span class="identity-label"><strong>接入系统</strong><small>{{ catalogSummary }}</small></span>
        </summary>
        <ul v-if="registeredSystems.size" class="system-list" role="list">
          <li v-for="[name, environments] in registeredSystems" :key="name">
            <span>{{ name }}</span>
            <small>{{ [...environments].join('、') }}</small>
          </li>
        </ul>
        <p v-else class="systems-empty">{{ serviceCatalog ? '暂无接入系统' : catalogSummary }}</p>
        <dl v-if="!demo">
          <dt>用户</dt><dd>{{ identity.user_id }}</dd>
          <dt>租户</dt><dd>{{ identity.tenant_id }}</dd>
          <dt>权限</dt><dd>{{ identity.role }}</dd>
        </dl>
      </details>
      <nav class="workspace-nav" aria-label="工作台导航">
        <a v-for="link in navigation" :key="link.href" class="nav-link" :href="link.href"
          :aria-current="link === currentLink ? (identity ? 'page' : 'location') : undefined"
          @click="link === connectionLink && focusAccessToken($event)">
          <span class="workspace-icon" :class="`icon-${link.icon}`" aria-hidden="true">
            <span v-if="link.icon === 'diagnose'" class="diagnose-lens"></span>
          </span>{{ link.label }}
        </a>
      </nav>
      <section v-if="!identity" class="steps" aria-labelledby="workflow-heading">
        <h2 id="workflow-heading">处理流程</h2>
        <ol>
          <li>选择服务，登记故障</li>
          <li>诊断并核查证据</li>
          <li>核实业务恢复，确认结案</li>
        </ol>
      </section>
      <footer v-if="!demo" class="sidebar-footer">
        <a class="docs-link" href="/docs" target="_blank" rel="noopener">后端接口文档 <span aria-hidden="true">↗</span></a>
      </footer>
    </aside>
    <div class="workspace">
      <header class="topbar">
        <div class="breadcrumb">工作空间 <span aria-hidden="true">›</span> <strong>{{ identity ? currentLink.label : '身份连接' }}</strong></div>
        <div class="topbar-actions">
          <span v-if="demo" class="demo-status">本地演示</span>
          <span v-else class="connection" :class="{ online: health === '后端已连接' }" role="status">{{ health }}</span>
          <button v-if="identity" class="session-button" type="button" @click="switchIdentity">{{ demo ? '查看连接页' : '切换身份 / 退出' }}</button>
        </div>
      </header>
      <main id="main-content" ref="mainContent" class="workspace-page" tabindex="-1">
        <div class="page-heading">
          <span class="workspace-icon page-symbol" :class="`icon-${pageIcon}`" aria-hidden="true">
            <span v-if="pageIcon === 'diagnose'" class="diagnose-lens"></span>
          </span>
          <h1 ref="workspaceHeading" tabindex="-1">{{ showingIncidents || !identity ? 'OpsPilot Action' : currentLink.label }}</h1>
        </div>
        <template v-if="identity">
          <IncidentPanel ref="incidentPanel" v-show="showingIncidents" :key="identityVersion" :ready="true" :workbench-active="showingIncidents" :tenant-id="identity.tenant_id" :user-id="identity.user_id" :role="identity.role" :demo-incident-id="demo?.incidentId" :fetcher="authenticatedFetch"
            :repairs-enabled="!demo && identity.repairs_enabled === true"
            @service-catalog="identity && (serviceCatalog = $event)" />
          <AlertPanel v-if="currentLink === alertLink" :key="identityVersion" :catalog="serviceCatalog"
            :fetcher="authenticatedFetch" :can-open="!!incidentPanel?.canOpen" @open-incident="openAlertIncident" />
          <EventPanel v-if="currentLink === eventLink" :key="identityVersion" :catalog="serviceCatalog" :route="routeHash"
            :fetcher="authenticatedFetch" :can-open="!!incidentPanel?.canOpen" @open-incident="openAlertIncident" />
          <OperationsPanel v-if="currentLink === opsLink" :key="identityVersion" :fetcher="authenticatedFetch"
            :can-open="!!incidentPanel?.canOpen" @open-incident="openAlertIncident" @changed="incidentPanel?.reloadServices()" />
          <GrafanaDashboard v-if="currentLink === monitoringLink" :catalog="serviceCatalog" />
          <RunbookPanel v-if="isOperator" v-show="showingRunbooks" id="runbook-library" :key="`runbooks-${identityVersion}`" :read-only="!!demo" :fetcher="authenticatedFetch" />
        </template>
        <section v-else class="welcome" aria-labelledby="welcome-heading">
          <h2 id="welcome-heading">连接工作台</h2>
          <p>验证身份后，即可查看你有权访问的服务和工单。</p>
          <form class="auth-card" @submit.prevent="authenticate()">
            <label for="access-token">访问令牌</label>
            <input id="access-token" ref="accessTokenInput" v-model="draftToken" type="password" autocomplete="off" spellcheck="false" maxlength="512" placeholder="粘贴本项目 token" aria-describedby="token-hint" :aria-invalid="error ? true : undefined" :disabled="authenticating" :readonly="!!demo" />
            <p v-if="error" class="auth-error" role="alert">{{ error }}</p>
            <div class="auth-actions">
              <p v-if="demo" id="token-hint">已填入演示令牌，可以直接进入工作台。</p>
              <p v-else id="token-hint">请使用本地凭据文件中的 token。<br />令牌仅保存在当前页面内存中。</p>
              <button class="primary" type="submit" :disabled="authenticating">{{ authenticating ? '正在验证…' : '验证身份并连接' }} <span aria-hidden="true">→</span></button>
            </div>
          </form>
        </section>
      </main>
    </div>
  </div>
</template>

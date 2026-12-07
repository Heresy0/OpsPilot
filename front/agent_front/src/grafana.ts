export const grafanaEnvironments = [
  { id: 'staging', label: '预发' },
  { id: 'production', label: '生产' },
] as const

type GrafanaEnvironment = typeof grafanaEnvironments[number]['id']

const embedUrls: Record<GrafanaEnvironment, string | undefined> = {
  staging: import.meta.env.VITE_GRAFANA_STAGING_EMBED_URL,
  production: import.meta.env.VITE_GRAFANA_PRODUCTION_EMBED_URL,
}

export const grafanaWorkerService = (import.meta.env.VITE_GRAFANA_WORKER_SERVICE as string | undefined)?.trim() || 'enterprise-indexing'

export function grafanaEmbedAddress(environment: GrafanaEnvironment) {
  return embedUrls[environment]?.trim()
}

const soloPath = /\/d-solo(\/[^/]+(?:\/[^/]+)?\/?)$/

export function parseGrafanaEmbedUrl(address: string) {
  const rootRelative = address.startsWith('/') && !address.startsWith('//')
  if (!rootRelative && !/^https?:\/\//i.test(address)) return null
  try {
    const url = new URL(address, window.location.origin)
    if (rootRelative && url.origin !== window.location.origin) return null
    if (url.username || url.password || !soloPath.test(url.pathname)) return null
    if ([...url.searchParams.keys()].some(key => ['auth_token', 'access_token'].includes(key.toLowerCase()))) return null
    return url
  } catch {
    return null
  }
}

export function grafanaDashboardUrl(environment: GrafanaEnvironment) {
  const address = grafanaEmbedAddress(environment)
  const url = address ? parseGrafanaEmbedUrl(address) : null
  if (!url) return null

  url.pathname = url.pathname.replace(soloPath, '/d$1')
  for (const parameter of ['panelId', 'viewPanel', 'editPanel', 'from', 'to', 'time', 'time.window', '__feature.dashboardSceneSolo']) {
    url.searchParams.delete(parameter)
  }
  return url
}

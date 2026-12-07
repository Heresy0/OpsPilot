import type { RepairRecommendation } from './repairs'

type Fields = {
  title: string
  symptoms: string
  purpose: 'diagnosis' | 'status_check'
  service: string
  environment: 'production' | 'staging'
  service_version: string
  start: string
  end: string
  occurred_at: string
  impact: string
  reported_severity: string
  demo_case_id: string | null
}

type Incident = Fields & {
  id: string
  revision: number
  latest_run_id: string | null
  business_status: 'open' | 'awaiting_confirmation'
}

export const demoToken = 'incident-offline-demo'
export const demoIncidentId = 'demo-ticket-001'
const demoRunId = 'demo-run-001'
const identity = { tenant_id: 'offline-demo', user_id: 'demo-operator', role: 'operator' }

const indexService = { service: 'knowledge-indexer', environment: 'production', service_version: 'v2.8.1' } as const
const searchService = { service: 'knowledge-search', environment: 'staging', service_version: 'v3.1.0' } as const
const demoServices = [
  { ...indexService, metrics: [{ name: 'queue_depth', unit: 'jobs' }, { name: 'active_workers', unit: 'workers' }] },
  { ...searchService, metrics: [{ name: 'request_p95', unit: 'ms' }, { name: 'http_5xx_rate', unit: '%' }] },
]

const scenarios = [
  {
    case_id: 'case_001', synthetic: true,
    fields: {
      ...indexService,
      title: '知识库文档索引积压',
      symptoms: '新上传的文档超过 20 分钟仍未进入检索结果。工单要求核对消费队列和索引工作进程。',
      purpose: 'diagnosis',
      start: '2026-12-04T01:00:00Z', end: '2026-12-04T02:00:00Z', occurred_at: '2026-12-04T01:24:00Z',
      impact: '新资料暂时无法检索，已发布文档仍可访问。', reported_severity: 'high', demo_case_id: 'case_001',
    } satisfies Fields,
    evidence: [
      {
        evidence_id: 'EV_QUEUE', kind: 'observation', locator: 'demo://knowledge-indexer/metrics',
        excerpt: '40 分钟内积压从 13 增至 184，活跃消费进程数由 3 降至 0。',
        payload: { queue_depth: { before: 13, after: 184 }, active_workers: { before: 3, after: 0 } },
        hash: '84a0abc136de65e92fba94c0a8b450afc0a4ada0e9259e474f5361baa164accb',
      },
      {
        evidence_id: 'EV_WORKER', kind: 'observation', locator: 'demo://knowledge-indexer/logs',
        excerpt: '示例日志连续记录消费者租约超时。',
        payload: { at: '2026-12-04T01:23:46Z', event: 'consumer_lease_timeout', worker: 'index-worker-02' },
        hash: '43a27a14f201b16e6b24c9c492e9d8d45b53edc5e6fd74da5d0484e21318f9d5',
      },
    ],
    conclusion: '队列持续增长且消费进程退出，支持「索引消费者停止处理」这一直接原因。租约超时的上游原因仍待核对。',
    nextStep: '请索引平台值班人员核对近期调整与租约服务状态。恢复后检查消费进程数、队列下降趋势，并用一份新文档确认检索可见。',
    missing: '缺少同一窗口内租约服务的连接错误与变更记录。',
  },
  {
    case_id: 'case_002', synthetic: true,
    fields: {
      ...searchService,
      title: '检索接口延迟巡检',
      symptoms: '核对固定窗口内的检索接口 P95 与 5xx 率，判断是否超过登记的告警阈值。',
      purpose: 'status_check',
      start: '2026-12-04T02:30:00Z', end: '2026-12-04T03:00:00Z', occurred_at: '2026-12-04T02:52:00Z',
      impact: '例行巡检，尚无用户报告。', reported_severity: 'low', demo_case_id: 'case_002',
    } satisfies Fields,
    evidence: [
      {
        evidence_id: 'EV_LATENCY', kind: 'observation', locator: 'demo://knowledge-search/metrics',
        excerpt: 'P95 峰值为 248 ms，低于示例告警阈值 500 ms。',
        payload: { peak_request_p95_ms: 248, alert_threshold_ms: 500 },
        hash: 'd8ac0d4de81ad35e80700065a86dd1718286709068c4705cd244a0913374513b',
      },
      {
        evidence_id: 'EV_ERRORS', kind: 'observation', locator: 'demo://knowledge-search/errors',
        excerpt: 'HTTP 5xx 峰值为 0.1%，低于示例告警阈值 1%。',
        payload: { peak_http_5xx_rate: 0.1, alert_threshold: 1, unit: '%' },
        hash: '2ce0c7bcd0ca9ca63723f0c7445569ea2b84d7781598d7396dcc828952d018be',
      },
    ],
    conclusion: '两个样例指标在所列窗口内均低于告警阈值。',
    nextStep: '继续常规巡检；若出现检索超时，补充请求标识与对应链路记录。',
    missing: '未覆盖单租户尾延迟及其他服务指标。',
  },
] as const

const runbookBindings = [
  { ...indexService, chunk_size: 800, chunk_overlap: 120 },
  { ...searchService, chunk_size: 800, chunk_overlap: 120 },
]

const runbooks = {
  [indexService.service]: [
    { document_id: 'demo-runbook-001', source_name: '文档索引消费者排障手册.md', category: 'resource', chunks: 6, updated_at: '2026-12-04T00:00:00Z' },
    { document_id: 'demo-runbook-002', source_name: '索引队列告警与值班交接.md', category: 'configuration', chunks: 4, updated_at: '2026-12-03T04:00:00Z' },
  ],
  [searchService.service]: [
    { document_id: 'demo-runbook-003', source_name: '检索服务延迟巡检.md', category: 'resource', chunks: 3, updated_at: '2026-12-02T03:00:00Z' },
  ],
}

const detail = (message: string, status: number) => Response.json({ detail: message }, { status })
const isObject = (value: unknown): value is Record<string, unknown> => typeof value === 'object' && value !== null && !Array.isArray(value)
const isNonBlank = (value: unknown, max: number): value is string => typeof value === 'string' && !!value.trim() && value.length <= max
const isKnownService = (fields: Pick<Fields, 'service' | 'environment' | 'service_version'>) => demoServices.some(item =>
  item.service === fields.service && item.environment === fields.environment && item.service_version === fields.service_version)

function formFields(body: unknown): Fields | null {
  if (!isObject(body)) return null
  const { title, symptoms, purpose, service, environment, service_version, start, end, occurred_at, impact, reported_severity, demo_case_id } = body
  if (!isNonBlank(title, 160) || !isNonBlank(symptoms, 2000) || !isNonBlank(service, 80) || !isNonBlank(service_version, 40)
    || (purpose !== 'diagnosis' && purpose !== 'status_check') || (environment !== 'staging' && environment !== 'production')
    || typeof start !== 'string' || typeof end !== 'string' || typeof occurred_at !== 'string'
    || typeof impact !== 'string' || impact.length > 500 || typeof reported_severity !== 'string'
    || !['unknown', 'low', 'medium', 'high', 'critical'].includes(reported_severity)
    || (demo_case_id !== null && typeof demo_case_id !== 'string')) return null

  const first = Date.parse(start), last = Date.parse(end), occurred = Date.parse(occurred_at)
  if (!Number.isFinite(first) || !Number.isFinite(last) || !Number.isFinite(occurred)
    || last <= first || last - first > 86400000 || occurred < first || occurred > last) return null

  return { title, symptoms, purpose, service, environment, service_version, start, end, occurred_at, impact, reported_severity, demo_case_id }
}

function hasScenarioWindow(fields: Fields, fixture: Fields) {
  return fields.service === fixture.service && fields.environment === fixture.environment && fields.service_version === fixture.service_version
    && Date.parse(fields.start) === Date.parse(fixture.start) && Date.parse(fields.end) === Date.parse(fixture.end)
}

function makeRun(incident: Incident, scenario: typeof scenarios[number], runId: string) {
  const evidence = scenario.evidence.map(item => ({ ...item, data_version: 'offline-demo-v1' }))
  const reportTitle = incident.purpose === 'status_check' ? '状态核查示例报告' : '故障诊断示例报告'
  const recommendation: RepairRecommendation = {
    action: scenario.nextStep, condition: '核对所列观测窗口和样例证据。',
    expected_result: '确认仍需补充的观测或记录。', risk: '目前只建议核查记录。', requires_approval: false,
  }
  const report = {
    run_id: runId,
    status: 'completed',
    business_result: incident.purpose === 'status_check' ? 'status_checked' : 'diagnosis_available',
    review_status: 'not_performed',
    purpose: incident.purpose,
    execution_mode: 'scripted_control_only',
    incident_snapshot: { ...incident },
    final: [
      `# ${reportTitle}`, '本报告来自浏览器内置的合成观测。',
      '## 当前结论', scenario.conclusion,
      '## 样例证据', ...evidence.map(item => `- **${item.evidence_id}** ${item.excerpt}`),
      '## 下一步核查', scenario.nextStep,
    ].join('\n'),
    run_summary: { model_calls: 0, tool_calls: 0, termination_reason: '合成案例回放完成' },
    evidence,
    output: {
      findings: evidence.map(item => ({ summary: item.excerpt, evidence_ids: [item.evidence_id] })),
      hypotheses: [{ summary: scenario.conclusion }],
      recommended_actions: [recommendation],
      missing_information: [scenario.missing],
    },
    reviews: [{ status: 'not_performed', note: '使用预置示例报告和记录。' }],
  }
  const events = [
    { seq: 1, type: 'role', role: 'planner', name: '载入合成案例', status: 'completed', message: '读取浏览器内置的工单和观测窗口。' },
    { seq: 2, type: 'tool', role: 'investigator', name: '读取样例观测', status: 'completed', message: `载入 ${evidence.length} 条本地记录。` },
    { seq: 3, type: 'role', role: 'synthesizer', name: '整理示例报告', status: 'completed', message: '报告附样例证据和人工核查建议。' },
    { seq: 4, type: 'final', ...report },
  ]
  return { report, events }
}

function listBounds(params: URLSearchParams) {
  const offset = Math.max(0, Math.floor(Number(params.get('offset')) || 0))
  const limit = Math.min(100, Math.max(1, Math.floor(Number(params.get('limit')) || 20)))
  return { offset, limit }
}

export function createDemoFetcher() {
  const first: Incident = {
    ...scenarios[0].fields, id: demoIncidentId, revision: 1, latest_run_id: demoRunId, business_status: 'awaiting_confirmation',
  }
  const second: Incident = {
    ...scenarios[1].fields, id: 'demo-ticket-002', revision: 1, latest_run_id: null, business_status: 'open',
  }
  const incidents = new Map([[second.id, second], [first.id, first]])
  const runs = new Map([[demoRunId, makeRun(first, scenarios[0], demoRunId)]])
  const diagnosisRequests = new Map<string, string>()
  const servedOrigin = globalThis.location?.origin
  const origin = servedOrigin && servedOrigin !== 'null' ? servedOrigin : 'http://offline-demo.test'

  // Every response is generated here from local fixtures or transient browser state.
  return async (input: string | URL | Request, init?: RequestInit): Promise<Response> => {
    const url = new URL(input instanceof Request ? input.url : input, origin)
    const request = new Request(input instanceof Request ? input : url, init)
    const { pathname, searchParams } = url
    const { method, signal } = request
    signal.throwIfAborted()
    if (url.origin !== origin) return detail('离线演示无法访问其他服务。', 403)
    if (method === 'GET' && pathname === '/health') return Response.json({ status: 'ok' })
    if (request.headers.get('Authorization') !== `Bearer ${demoToken}`) return detail('演示身份已失效，请重新打开离线工作台。', 401)

    if (method === 'GET' && pathname === '/api/v1/auth/me') return Response.json(identity)
    if (method === 'GET' && pathname === '/api/v1/incident-services') return Response.json({ items: demoServices })
    if (method === 'GET' && pathname === '/api/v1/incident-demo-cases') {
      return Response.json({ items: scenarios.map(({ case_id, synthetic, fields }) => ({ case_id, synthetic, fields })) })
    }
    if (method === 'GET' && pathname === '/api/v1/runbooks/services') return Response.json({ items: runbookBindings })
    if (method === 'GET' && pathname === '/api/v1/runbooks') {
      const binding = runbookBindings.find(item => item.service === searchParams.get('service')
        && item.environment === searchParams.get('environment') && item.service_version === searchParams.get('service_version'))
      return binding ? Response.json({ index_ready: true, items: runbooks[binding.service] }) : detail('演示资料范围不存在。', 404)
    }
    if (pathname === '/api/v1/runbooks/preview' || pathname === '/api/v1/runbooks/upload') {
      return detail('离线演示展示内置手册。手册预览及导入需连接后端。', 403)
    }

    const [prefix, version, resource, id, action, ...extra] = pathname.split('/').filter(Boolean)
    if (prefix !== 'api' || version !== 'v1') return detail('离线演示中没有此资源。', 404)
    if (resource === 'runs' && id && method === 'GET' && !extra.length) {
      const run = runs.get(id)
      if (!run) return detail('未找到此次示例运行。', 404)
      if (!action) return Response.json({ status: run.report.status, result: run.report })
      if (action === 'events') {
        const cursor = Math.max(Number(searchParams.get('after_seq')) || 0, Number(request.headers.get('Last-Event-ID')) || 0)
        const stream = run.events.filter(event => event.seq > cursor).map(event => `id: ${event.seq}\ndata: ${JSON.stringify(event)}\n\n`).join('')
        return new Response(stream, { headers: { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' } })
      }
    }
    if (resource !== 'incidents') return detail('离线演示中没有此资源。', 404)

    const { offset, limit } = listBounds(searchParams)
    if (!id && method === 'GET') {
      const newest = [...incidents.values()].reverse()
      return Response.json({ items: newest.slice(offset, offset + limit), offset, limit })
    }

    if ((!id && method === 'POST') || (id && !action && method === 'PATCH')) {
      const body: unknown = await request.json().catch(() => null)
      signal.throwIfAborted()
      const current = id ? incidents.get(id) : undefined
      if (id && !current) return detail('未找到此演示工单。', 404)
      if (current && (!isObject(body) || body.revision !== current.revision)) return detail('工单已更新，请刷新后再保存。', 409)
      const fields = formFields(current && isObject(body) ? body.changes : body)
      if (!fields || !isKnownService(fields)) return detail('请核对演示服务、工单字段和观测时间。', 422)
      if (fields.demo_case_id && !scenarios.some(item => item.case_id === fields.demo_case_id && hasScenarioWindow(fields, item.fields))) {
        return detail('开发案例使用固定的服务与观测窗口，请重新选择案例。', 422)
      }
      const row: Incident = { ...fields, id: current?.id || `demo-ticket-${String(incidents.size + 1).padStart(3, '0')}`, revision: (current?.revision ?? 0) + 1,
        latest_run_id: current?.latest_run_id ?? null, business_status: 'open' }
      incidents.set(row.id, row)
      return Response.json(row, { status: current ? 200 : 201 })
    }

    const current = id ? incidents.get(id) : undefined
    if (!current) return detail('未找到此演示工单。', 404)
    if (method === 'GET' && !action) return Response.json(current)
    if (method === 'GET' && (action === 'repair-capabilities' || action === 'repairs') && !extra.length) {
      return Response.json({ items: [] })
    }
    if (method === 'GET' && action === 'diagnoses' && !extra.length) {
      const history = [...runs.values()].reverse().filter(run => run.report.incident_snapshot.id === current.id)
      const items = history.slice(offset, offset + limit).map(({ report }) => ({ run_id: report.run_id, status: report.status,
        revision: report.incident_snapshot.revision, summary: report.run_summary }))
      const totals = { runs: history.length, model_calls: 0, tool_calls: 0, input_tokens_known: 0, output_tokens_known: 0, unmeasured_runs: 0 }
      return Response.json({ items, totals })
    }
    if (method === 'POST' && action === 'diagnoses' && !extra.length) {
      const body: unknown = await request.json().catch(() => null)
      signal.throwIfAborted()
      if (!isObject(body) || !isNonBlank(body.request_key, 80)) return detail('缺少有效的启动请求编号。', 422)
      if (body.execution_mode !== 'scripted_control_only') return detail('离线演示只支持合成案例。真实诊断需连接后端。', 403)
      const incident = incidents.get(current.id)!
      const scenario = scenarios.find(item => item.case_id === incident.demo_case_id)
      if (!scenario) return detail('请创建或保存一个开发案例工单，再启动免费演示。', 422)
      const requestKey = `${incident.id}:${body.request_key}`
      const previousRunId = diagnosisRequests.get(requestKey)
      const runId = previousRunId || `demo-run-${String(runs.size + 1).padStart(3, '0')}`
      if (!previousRunId) {
        const updated: Incident = { ...incident, latest_run_id: runId, business_status: 'awaiting_confirmation' }
        incidents.set(incident.id, updated)
        runs.set(runId, makeRun(updated, scenario, runId))
        diagnosisRequests.set(requestKey, runId)
      }
      return Response.json({ run_id: runId, incident_id: incident.id, replayed: !!previousRunId,
        result_url: `/api/v1/runs/${runId}`, event_url: `/api/v1/runs/${runId}/events` }, { status: 202 })
    }
    if (method === 'POST' && action === 'followups') return detail('离线演示可查看诊断历史。提交关联诊断需连接后端。', 403)
    if (method === 'POST' && action === 'repairs') return detail('离线演示无法创建、批准或执行修复。', 403)
    if (method === 'POST' && action === 'resolution') return detail('离线演示仅提供示例报告。保存人工结论需连接后端。', 403)
    return detail('离线演示中没有此资源。', 404)
  }
}

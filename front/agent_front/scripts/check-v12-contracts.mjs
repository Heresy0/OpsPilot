// 与 Go 和 Python 共用仓库样本，不将测试身份或数据打包进工作台。
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

const read = (name) =>
  JSON.parse(readFileSync(new URL(`../../../fixtures/v12/${name}.json`, import.meta.url), 'utf8'))
const { events, detail, members, timeline, enums, errors, event, unconfirmed } = read('contracts')

test('工单链接只在回执确认后出现，监控恢复与业务结案分开展示', () => {
  const [watching, confirmed] = events.items
  for (const item of [watching, unconfirmed, confirmed]) {
    assert.ok(enums.status.includes(item.status))
    assert.ok(enums.dispatch.includes(item.dispatch))
    assert.ok(enums.severity.includes(item.severity))
    assert.ok(enums.severity.includes(item.peak_severity))
    assert.equal(item.incident_id, item.dispatch === 'completed' ? item.job_id : null)
    assert.equal(item.business_status, item.incident_id ? 'open' : null)
  }
  assert.equal(watching.dispatch, 'none')
  assert.equal(watching.job_id, null)
  assert.equal(unconfirmed.dispatch, 'running')
  assert.equal(unconfirmed.job_id, event.incident_id)
  assert.equal(confirmed.incident_id, event.receipt.incident_id)
  assert.equal(confirmed.status, 'resolved')
  assert.ok(enums.business_status.includes(confirmed.business_status))
  assert.deepEqual({ ...detail, ...confirmed }, detail)
})

test('事件详情、成员和时间线可以按 ID 与建单时修订关联', () => {
  const { request } = event
  const ids = new Set(members.items.map((row) => row.alert_id))
  assert.equal(ids.size, detail.total_count)
  assert.equal(members.items.filter((row) => row.status === 'firing').length, detail.active_count)
  assert.ok(ids.has(detail.primary_alert_id))
  assert.ok(ids.has(detail.trigger_alert_id))
  assert.ok(enums.ticket_mode.includes(detail.policy_snapshot.ticket_mode))
  assert.ok(enums.ticket_reason.includes(request.ticket_reason))
  assert.equal(request.event_id, detail.event_id)
  assert.equal(request.event_revision, detail.event_revision)
  assert.ok(request.event_revision < detail.revision)
  for (const page of [events, members, timeline]) assert.equal(page.next, null)
  for (const row of [...members.items, ...timeline.items]) {
    assert.equal(row.event_id, detail.event_id)
    if (row.alert_id) assert.ok(ids.has(row.alert_id))
    if (row.job_id) assert.equal(row.job_id, detail.job_id)
  }
  let previous = 0
  for (const row of timeline.items) {
    assert.ok(row.seq > previous)
    assert.ok(row.revision <= detail.revision)
    assert.ok(enums.action.includes(row.action))
    previous = row.seq
  }
  assert.equal(timeline.items.find((row) => row.action === 'ticket_requested').revision, request.event_revision)
})

test('不可见、修订冲突和上游故障返回可区分的错误', () => {
  const codes = Object.fromEntries(errors.map(({ status, body }) => [body.detail, status]))
  assert.equal(codes.EVENT_NOT_FOUND, 404)
  assert.equal(codes.EVENT_REVISION_CONFLICT, 409)
  assert.equal(codes.EVENT_UPSTREAM_UNAVAILABLE, 503)
  assert.equal(codes.ALERT_INCIDENT_DELIVERY_CONFLICT, 409)
})

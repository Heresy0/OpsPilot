"""T11 · 独立浏览器上下文，仅允许本轮工作台来源。"""
import hashlib
import json
import secrets

from scripts.rehearse_v1 import save, wait
from benchmarks.alerts.checks import check, resolved
from benchmarks.alerts.lab import stop
from benchmarks.alerts.replay import alert
from benchmarks.alerts.ui import browser_executable
from .replay import Replay

SCOPE = '?service=worker&environment=staging'


def signal(index):
    row = alert(index, ns=index)
    row['labels']['severity'] = 'medium'
    return row


def configure_ui(lab):
    """Only these two temporary routes are owned by Alice. Bob has no event permission."""
    check(lab.env['OPSPILOT_DRILL'] == 'offline' and lab.env['MODEL_API_KEY'] == 'offline-only',
          'UI requires the isolated scripted adapter')
    for name in ('services', 'routes', 'auth'):
        path = lab.home/(name + '.json')
        data = json.loads(path.read_text(encoding='utf-8'))
        if name == 'services':
            checkout = data['services'][1]
            checkout['users'] = ['alice', 'bob']
            checkout['observations']['alerts']['owner'] = 'alice'
        elif name == 'routes':
            data['routes'][1]['owner'] = 'alice'
        else:
            token = secrets.token_hex(32)
            lab.headers['reader'] = {'Authorization': 'Bearer ' + token}
            data['principals'].append(dict(tenant_id='qa', user_id='reader', role='user',
                                           token_sha256=hashlib.sha256(token.encode()).hexdigest()))
        save(path, data)
    policy = dict(policy='worker-signal', revision=1, rules=['WorkerDown'], window_seconds=300,
                  ticket_mode='record_only')
    path = lab.home/'ui-events.json'
    save(path, dict(routes=[dict(source='qa-worker', service='worker', environment='staging', policies=[policy])]))
    lab.env.update(OPSPILOT_EVENT_MODE='active', OPSPILOT_EVENT_RULES_FILE=str(path))


def browser(lab):
    from playwright.sync_api import expect, sync_playwright

    configure_ui(lab)
    lab.start_web()
    lab.start_go()

    trace = Replay(lab)
    post = trace.send

    def read(path):
        return lab.get('worker', path).raise_for_status().json()

    def event():
        return read('events'+SCOPE)['items'][0]

    def send(batch):
        post(batch)
        check(event()['active_count'] == 0, 'resolved group still firing')

    # Two pages of events, one active group with two pages of members and timeline records.
    for i in range(1, 22):
        item = signal(i)
        trace.label([item], f'closed-{i}')
        send([item, resolved(item)])
    current = [signal(i) for i in range(22, 47)]
    trace.label(current+[signal(47), signal(48)], 'active', 'manual')
    post(current[:1])
    post(current[1:])
    active = event()
    eid = active['event_id']
    check(active['total_count'] == 25 and active['dispatch'] == 'none', 'unexpected initial group')
    detail = 'events/' + eid
    anchor = read(detail+SCOPE)['primary_alert_id']
    deep_link = lab.web + '/#/events' + SCOPE + '&id=' + eid
    errors, writes, actions = [], [], []
    expect.set_options(timeout=15000)
    with sync_playwright() as pw:
        client = pw.chromium.launch(executable_path=browser_executable(), headless=True)
        try:
            context = client.new_context(viewport={'width': 1440, 'height': 1000}, locale='zh-CN',
                                         service_workers='block')
            def local(route):
                if not route.request.url.startswith(lab.web+'/'):
                    route.abort()
                    return
                if '/api/v1/events/' in route.request.url and route.request.method == 'POST':
                    writes.append(route.request.url.split('?')[0].split('/')[-1])
                route.continue_()

            context.route('**/*', local)
            page = context.new_page()
            page.set_default_timeout(15000)
            page.on('pageerror', lambda exc: errors.append(type(exc).__name__))
            page.goto(lab.web+'/')

            def click(label):
                page.get_by_role('button', name=label, exact=True).first.click()

            def connect(name):
                page.locator('#access-token').fill(lab.headers[name]['Authorization'].split()[1])
                page.locator('form.auth-card button').click()
                expect(page.locator('nav a[href="#/incidents"]')).to_be_visible()

            def nav(name):
                page.locator('nav a[href="#/'+name+'"]').click()

            def capture(label):
                check(page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), 'page overflow: '+label)
                page.screenshot(path=str(lab.out/(label+'.png')))

            connect('worker')
            nav('events')
            listing = page.get_by_role('region', name='事件列表', exact=True)
            view = page.get_by_role('region', name='事件详情', exact=True)
            records = page.locator('.events .history')
            expect(listing.locator('article')).to_have_count(20)
            capture('events-desktop')
            click('下一页')
            expect(listing.locator('article')).to_have_count(2)
            # Suspend a reply while switching services. Stale rows and cursors must disappear.
            delayed = []
            pattern = '**/api/v1/events?*'
            page.route(pattern, lambda route: delayed.append(route), times=1)
            click('刷新事件')
            expect(listing.get_by_text('正在读取事件…')).to_be_visible()
            selector = page.locator('.events select').first
            selector.select_option(label='checkout · staging')
            expect(listing).to_contain_text('没有符合条件的事件')
            expect(listing).to_contain_text('第 1 页')
            check(len(delayed) == 1, 'loading response was not held')
            delayed.pop().abort()
            expect(listing.locator('article')).to_have_count(0)
            selector.select_option(label='worker · staging')
            page.locator('.events select').nth(1).select_option('firing')
            expect(listing.locator('article')).to_have_count(1)
            actions.extend(['two_pages', 'late_response', 'switch_scope', 'empty_filter'])

            # A timeout and a malformed deep link must not be rendered as empty success.
            page.route(pattern, lambda route: delayed.append(route), times=1)
            click('刷新事件')
            expect(listing.get_by_role('alert')).to_contain_text('超时', timeout=16000)
            delayed.pop().abort()
            page.goto(deep_link.replace(eid, 'invalid'))
            expect(page.locator('.events')).to_contain_text('事件编号无效')
            nav('alerts')
            rows = page.locator('.alerts article')
            expect(rows.first).to_contain_text('仅记录')
            nonprimary = next(row for row in rows.all() if anchor not in row.text_content())
            nonprimary.locator('a.linked-event').click()
            expect(view).to_contain_text(eid)
            expect(records.locator('li')).to_have_count(20)
            expect(records).to_contain_text('主告警')
            capture('detail-desktop')
            click('下一页')
            expect(records.locator('li')).to_have_count(5)
            click('事件时间线')
            expect(records.locator('li')).to_have_count(20)
            click('下一页')
            expect(records.locator('li')).to_have_count(5)
            actions.extend(['timeout', 'invalid_id', 'non_primary', 'member_pages', 'timeline_pages'])
            click('人工提单')
            form = view.locator('form')
            expect(form.locator('[type=submit]')).to_be_disabled()
            form.locator('input').fill('核对本轮服务可用性')
            post([signal(47)])
            click('确认人工提单')
            expect(view.get_by_role('alert')).to_contain_text('修订已变化')
            check(event()['job_id'] is None, 'conflicting revision created a job')
            click('刷新详情')
            expect(view).to_contain_text('26/26')
            click('人工提单')
            form.locator('input').fill('隔离复核建单')
            lost = []

            def lose_ack(route):
                result = route.fetch()
                lost.append((result.status, route.request.post_data_json))
                route.fulfill(status=503, json={'detail': 'EVENT_UPSTREAM_UNAVAILABLE'})

            page.route('**/api/v1/events/*/ticket?*', lose_ack, times=1)
            form.locator('[type=submit]').evaluate('(button) => { button.click(); button.click() }')
            expect(view.get_by_role('alert')).to_contain_text('暂不可用')
            check(len(lost) == 1 and lost[0][0] == 202, 'missing simulated receipt')
            with page.expect_request('**/api/v1/events/*/ticket?*') as replay:
                click('重试原请求')
            check(replay.value.post_data_json == lost[0][1], 'retry key or revision changed')
            check(lab.drain(30) == {'completed': 1}, 'duplicate or unconfirmed ticket')
            iid = event()['incident_id']
            click('刷新详情')
            expect(view).to_contain_text(iid)
            expect(view).to_contain_text('已建单')
            click('事件时间线')
            expect(records).to_contain_text('隔离复核建单')
            expect(records.locator('li').filter(has_text='隔离复核建单')).to_have_count(1)
            expect(records).to_contain_text('alice')
            actions.extend(['revision_conflict', 'duplicate_click', 'lost_receipt_replay', 'audit'])

            # The sample adapter is injected by OPSPILOT_DRILL=offline before any run is admitted.
            path = 'incidents/'+iid
            check(lab.get('checkout', path).status_code == 404, 'foreign ticket exposed')
            check(lab.get('checkout', detail+SCOPE).status_code in (403, 404), 'foreign event exposed')
            result = lab.client.post(lab.web+'/api/v1/'+path+'/diagnoses', headers=lab.headers['worker'],
                json=dict(request_key='browser-snapshot', execution_mode='live', model_budget=8, tool_budget=12))
            rid = result.raise_for_status().json()['run_id']
            report = wait('offline report', lambda: read('runs/'+rid).get('result'), 60)
            check(report['event_snapshot']['omitted_count'] == 6, 'missing snapshot')
            post([signal(48)])
            click('打开主工单 ↗')
            editor = page.locator('#ticket-editor')
            expect(editor.locator('.ticket-id')).to_have_text(iid)
            expect(editor.locator('.joint')).to_contain_text('事件有更新')
            expect(editor.locator('.joint')).to_contain_text('省略 6 条')
            expect(editor.locator('.diagnosis-report')).to_contain_text('联合诊断快照')
            page.get_by_role('tab', name='工单信息').click()
            expect(editor.get_by_label('已登记服务')).to_be_disabled()
            expect(editor.get_by_role('combobox', name='环境', exact=True)).to_be_disabled()
            page.get_by_role('tab', name='历史').click()
            click('查看此轮报告')
            expect(editor.locator('.history-body .joint')).to_contain_text('事件有更新')
            nav('operations')
            expect(page.locator('.operations')).to_contain_text('未获得自动诊断授权')
            page.locator('.operations a[href*="'+eid+'"]').click()
            expect(view).to_contain_text(iid)
            actions.extend(['original_incident', 'locked_scope', 'historical_report', 'queue_reason'])

            page.set_viewport_size({'width': 390, 'height': 844})
            expect(records.locator('li')).to_have_count(20)
            expect(records).to_contain_text('主告警')
            view.locator('.overview').evaluate("node => node.scrollIntoView({block: 'start'})")
            capture('detail-mobile')
            click('标记误合并')
            form.locator('input').fill('核查确认两类故障并存')
            click('确认标记误合并')
            expect(view).to_contain_text('已封窗')
            click('事件时间线')
            click('下一页')
            expect(records).to_contain_text('核查确认两类故障并存')
            count = len(writes)
            page.reload()
            connect('worker')
            page.goto(deep_link)
            expect(view).to_contain_text('已封窗')
            click('刷新详情')
            expect(view).to_contain_text(iid)
            check(count == len(writes) and writes == ['ticket', 'ticket', 'seal'], 'refresh or double-click repeated a write')
            nav('alerts')
            expect(rows.first.locator('.linked-event')).to_be_visible()
            rows.first.evaluate("node => node.scrollIntoView({block: 'start'})")
            capture('alert-mobile')
            rows.first.get_by_role('button', name='打开工单').click()
            expect(editor.locator('.ticket-id')).to_have_text(iid)
            expect(editor.locator('.ticket-id')).to_be_visible()
            expect(editor.locator('.event-link')).to_contain_text('监控触发中')
            editor.locator('.event-link').evaluate("node => node.scrollIntoView({block: 'start'})")
            capture('ticket-mobile')
            post([resolved(item) for item in current+[signal(47), signal(48)]])
            click('核对事件')
            expect(editor.locator('.event-link')).to_contain_text('监控恢复于')
            check(event()['business_status'] == 'awaiting_confirmation', 'monitoring recovery closed a ticket')
            page.get_by_role('tab', name='诊断', exact=True).click()
            editor.get_by_label('已确认原因').fill('隔离场景，人工核查')
            editor.get_by_label('实际处理与验证结果').fill('核实原事件中全部测试实例已恢复')
            click('确认已解决并保存经验')
            expect(editor.locator('.event-link')).to_contain_text('人工结案于')
            expect(editor.locator('.event-link')).to_contain_text('监控恢复于')
            check(event()['business_status'] == 'resolved', 'manual closure missing')
            actions.extend(['monitoring_recovery', 'manual_closure'])
            actions.extend(['misgrouped', 'refresh_read_only', 'mobile_link'])
            click('切换身份 / 退出')
            connect('checkout')
            page.goto(deep_link)
            expect(page.locator('.events')).to_contain_text('没有可查看的告警源')
            expect(page.locator('[data-event-id]')).to_have_count(0)
            click('切换身份 / 退出')
            connect('reader')
            page.goto(deep_link)
            expect(page.locator('nav a[href="#/events"]')).to_have_count(0)
            expect(page.locator('.events')).to_have_count(0)
            click('切换身份 / 退出')
            connect('worker')
            page.goto(deep_link)
            expect(view).to_contain_text(iid)
            ledger = trace.finish(allow_runs=True)
            check(ledger['confirmed'] == ledger['runs'] == ledger['automatic_records'] == 1
                  and not ledger['reserved'], 'UI action created a duplicate delivery or run')
            stop(lab.receiver)
            click('刷新详情')
            expect(view.get_by_role('alert')).to_contain_text('暂不可用')
            expect(view.locator('.overview')).to_have_count(0)
            actions.extend(['owner_isolation', 'reader_denied', 'upstream_unavailable'])
            check(not errors, 'browser errors: ' + str(errors))
            result = dict(actions=actions, errors=errors, event_id=eid, incident_id=iid, run_id=rid, ledger=ledger,
                          viewports=['1440x1000', '390x844'], accepted_manual=1,
                          expected_ticket_responses=[409, 202, 200])
            save(lab.out/'browser.json', result)
            return result
        except Exception:
            if 'page' in locals() and not page.is_closed():
                page.screenshot(path=str(lab.out/'failed.png'))
            raise
        finally:
            client.close()

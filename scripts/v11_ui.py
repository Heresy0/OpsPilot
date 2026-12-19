"""Optional browser checks against a disposable workbench only. No installed profile."""
import os
from pathlib import Path

from scripts.rehearse_v1 import save, wait
from scripts.v11_checks import check, resolved, summary
from scripts.v11_lab import stop
from scripts.v11_replay import RULES, alert, expected


def browser_executable():
    for home, suffix in [('PROGRAMFILES', 'Google/Chrome/Application/chrome.exe'),
                         ('PROGRAMFILES(X86)', 'Microsoft/Edge/Application/msedge.exe')]:
        if os.getenv(home):
            path = Path(os.environ[home])/suffix
            if path.is_file():
                return str(path)
    return None


def ui(lab):
    from playwright.sync_api import sync_playwright, expect
    lab.start_web()
    lab.start_go()
    data, actions, errors = [], [], []
    expect.set_options(timeout=12000)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=browser_executable(), headless=True)
        page = None
        try:
            ctx = browser.new_context(viewport={'width': 1440, 'height': 960}, locale='zh-CN')
            # Restrict the browser to the generated app origin, including assets.
            ctx.route('**/*', lambda route: route.continue_() if route.request.url.startswith(lab.web+'/')
                      else route.abort())
            page = ctx.new_page()
            page.set_default_timeout(12000)
            page.on('pageerror', lambda error: errors.append(type(error).__name__))
            page.goto(lab.web+'/')

            def navigate(name):
                page.locator('nav a[href="#/'+name+'"]').click()

            def connect(name):
                page.locator('#access-token').fill(lab.headers[name]['Authorization'].split()[1])
                page.locator('form.auth-card button').click()
                navigate('alerts')
                expect(page.locator('.alerts select').first).to_have_value('0')
                expect(page.locator('.alerts select').first.locator('option')).to_have_count(1)
                expect(page.locator('.alerts select').first.locator('option')).to_contain_text(name)

            def send(name, rows):
                lab.post(name,rows).raise_for_status()
                data.append((name,rows))

            connect('worker')
            section = page.locator('.alerts')
            heat = page.locator('.heat')
            expect(section).to_contain_text('没有符合当前筛选条件的告警')
            expect(heat).to_contain_text('状态未知')
            actions.append('warm_and_empty')
            wait('warm UI', lambda: summary(lab)['quality']=='complete', 85)
            expect(heat).to_contain_text('这个时间窗口内没有告警通知')
            actions.append('full_empty_window')
            worker = [alert(i) for i in range(26)]
            send('worker', worker+[worker[0]]*500+[resolved(worker[1])])
            send('worker', [alert(26,rule='RecoveryFirst')])
            send('checkout', [alert(0,'checkout'),resolved(alert(0,'checkout'))])
            check(lab.drain(20)=={'completed':28},'browser fixture failed')
            section.get_by_role('button',name='刷新告警').click()
            expect(section.locator('article')).to_have_count(20)
            select = heat.get_by_role('button', name='WorkerDown')
            expect(select).to_contain_text('触发 526')
            expect(heat).to_contain_text('告警风暴')
            expect(heat).to_contain_text('新派发 26')
            expect(heat).to_contain_text('积压采样 · 每 5 秒')
            page.screenshot(path=lab.out/'worker.png')
            page.set_viewport_size({'width':390,'height':844})
            expect(heat).to_be_visible()
            check(heat.evaluate('(node) => node.scrollWidth <= node.clientWidth + 1'), 'narrow viewport overflow')
            page.screenshot(path=lab.out/'mobile.png')
            page.set_viewport_size({'width':1440,'height':960})
            # Start on page two. Clicking a rule must reset the server cursor.
            next_page = section.get_by_role('button', name='下一页')
            next_page.click()
            expect(section.locator('article')).to_have_count(7)
            select.click()
            expect(select).to_be_disabled()
            expect(section.locator('.paging')).to_contain_text('第 1 页')
            expect(section.locator('article')).to_have_count(20)
            next_page.click()
            expect(section.locator('article')).to_have_count(6)
            actions.append('rule_cursor_reset_and_paging')
            section.locator('select').nth(1).select_option('resolved')
            expect(section.locator('article')).to_have_count(1)
            expect(section.locator('article')).to_contain_text('已恢复')
            expect(section.locator('article')).to_contain_text('已建单')
            actions.append('recovery_and_dispatch')
            ctx.set_offline(True)
            expect(heat).to_contain_text('网络已断开')
            ctx.set_offline(False)
            expect(heat).to_contain_text('触发 526')
            actions.append('offline_reconnect')

            def open_incident(name):
                op = section.locator('article').get_by_role('button', name='打开工单').first
                iid = op.get_attribute('title')
                op.click()
                expect(page.locator('#ticket-editor .ticket-id')).to_have_text(iid)
                page.screenshot(path=lab.out/(name+'-incident.png'))
                navigate('operations')
                jobs = page.locator('.operations article').filter(has_text=RULES[name])
                expect(jobs.first).to_contain_text('未获得自动诊断授权')
                expect(jobs.first).to_contain_text('自动预算 0 次')
                queue = lab.get(name, 'diagnosis-queue').raise_for_status().json()['items']
                check(any(j['incident_id']==iid and j['state']=='skipped' and j['reason']=='NOT_AUTHORIZED'
                          for j in queue), 'queue ticket not found')
                actions.append(name+'_incident_and_queue')
                return iid

            first = open_incident('worker')
            page.get_by_role('button',name='切换身份 / 退出').click()
            connect('checkout')
            expect(heat).to_contain_text('CheckoutErrors')
            expect(heat).not_to_contain_text('WorkerDown')
            expect(section.locator('article')).to_have_count(1)
            page.screenshot(path=lab.out/'checkout.png')
            second = open_incident('checkout')
            check(first!=second, 'shared ticket ID')
            check(lab.get('checkout','incidents/'+first).status_code==404, 'foreign incident accessible')
            actions.append('identity_isolation')
            # An unavailable summary must not hide the list or masquerade as zero.
            page.route('**/api/v1/alert-hotspots?*',lambda route:route.fulfill(status=503,json={}),times=1)
            navigate('alerts')
            expect(heat).to_contain_text('热点摘要读取失败')
            expect(section.locator('article')).to_have_count(1)
            expect(heat).to_contain_text('CheckoutErrors')
            page.route('**/api/v1/alert-hotspots?*',lambda route:route.fulfill(status=403,json={}),times=1)
            expect(heat).to_contain_text('访问权限已变更')
            expect(section.locator('article')).to_have_count(0)
            actions.extend(['upstream_failure_retry','revocation_clears_results'])
            stop(lab.receiver)
            lab.start_go({'OPSPILOT_HOTSPOT_MODE': 'off', 'OPSPILOT_ALERT_BATCH_WRITE': 'false',
                          'OPSPILOT_DISPATCH_WORKERS': '', 'OPSPILOT_DISPATCH_PER_ROUTE': ''})
            page.get_by_role('button', name='切换身份 / 退出').click()
            connect('worker')
            expect(heat).to_contain_text('未开启热点统计')
            expect(section).to_contain_text('本页告警组')
            expect(section.locator('article')).to_have_count(20)
            group = section.get_by_role('button', name='RecoveryFirst')
            if not group.count():
                next_page.click()
                expect(section.locator('article')).to_have_count(7)
            group.click()
            expect(section.locator('article')).to_have_count(1)
            expect(section.locator('article')).to_contain_text('RecoveryFirst')
            section.get_by_role('button', name='全部', exact=True).click()
            expect(section.locator('article').nth(1)).to_be_visible()
            page.screenshot(path=lab.out/'disabled.png')
            actions.append('serial_rollback_and_local_groups')
            check(not errors, 'browser runtime error')
        except Exception:
            if page and not page.locator('#access-token').count():
                page.screenshot(path=lab.out/'failure.png')
            raise
        finally:
            browser.close()
    save(lab.out/'input.json',data)
    result,_ = lab.audit(expected(data))
    return dict(**result,checks=actions,passed=not result['mismatch'])

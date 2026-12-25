"""T01：在同一对临时库上升级 V1.1，重放相同通知并核对丢失的回执。"""
import argparse
from contextlib import ExitStack
from datetime import datetime
import hashlib
import io
import json
from pathlib import Path
import secrets
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts.rehearse_v1 import save
from benchmarks.alerts.checks import check
from benchmarks.alerts.lab import Bridge, Lab, build, resources, stop
from benchmarks.alerts.replay import batches, expected


BASELINE = 'db0ca112409ea32991862ac6ad0dc0e4853f1bc8'


def build_v11(home):
    data = subprocess.check_output(['git', 'archive', BASELINE, 'app', 'control', 'config.json',
                                    'scripts/opspilot.py', 'scripts/opspilot_state.py'], cwd=ROOT)
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        archive.extractall(home, filter='data')
    (home / 'front/agent_front/dist').mkdir(parents=True)
    exe = home / 'receiver.exe'
    subprocess.run(['go', '-C', str(home / 'control'), 'build', '-o', str(exe), '.'], cwd=ROOT, check=True)
    return exe


def snapshot(lab, versions):
    with lab.database() as conn:
        control = conn.execute('SELECT max(version) FROM opspilot_control.schema_versions').fetchone()[0]
        jobs = conn.execute("""SELECT alert_id::text, id::text, state, attempt
                               FROM opspilot_control.incident_jobs ORDER BY alert_id""").fetchall()
    with lab.database('incident') as conn:
        incident = conn.execute('SELECT max(version) FROM incident_schema_versions').fetchone()[0]
        tickets = dict(conn.execute("""SELECT id, ROW(business_status,revision,alert_delivery_digest,document)::text
                                       FROM incidents""").fetchall())
    check((control, incident) == versions, '迁移版本不符')
    return jobs, tickets


def replay(lab, current):
    data = batches('mixed', 100, 10, 42)
    wanted = expected(data)
    save(lab.out / 'input.json', data)
    save(lab.out / 'expected.json', list(wanted.items()))
    proxy = Bridge(lab)
    settings = {'OPSPILOT_BRIDGE_URL': proxy.url}

    def submit(batch):
        service, items = batch
        response = lab.post(service, items)
        check(response.status_code == 202 and response.json()['accepted'] == len(items), '接收失败')

    lab.start_web()
    lab.start_go(settings)
    submit(data[0])
    check(lab.drain(20) == {'completed': 6}, '首批派发未完成')
    # Seed a previously closed ticket in the disposable V1.1 database.
    with lab.database('incident') as conn:
        closed = conn.execute("""UPDATE incidents SET business_status='resolved', revision=7
            WHERE id=(SELECT min(id) FROM incidents) RETURNING id""").fetchone()[0]
    path = 'incidents/' + closed
    history = lab.get('worker', path).raise_for_status().json()
    check(history['business_status'] == 'resolved' and history['revision'] == 7, '旧工单读取失败')

    # One route has one dispatch slot. Interrupt Go after Python commits,
    # leaving both a live lease and pending jobs in the old control database.
    proxy.mode = 'hold_receipt'
    for batch in data[1:]:
        submit(batch)
    check(proxy.blocked.wait(15), '未截获已提交的回执')
    stop(lab.receiver)
    proxy.resume.set()
    lab.stop_web()
    before, tickets = snapshot(lab, (2, 5))
    lost = [jid for _, jid, state, _ in before if state == 'running']
    check(len(before) == 10 and len(lost) == 1 and lost[0] in tickets and len(tickets) == 7
          and sum(state == 'pending' for _, _, state, _ in before) == 3, '未形成预期在途状态')

    lab.exe = current
    lab.start_web()
    lab.start_go(settings)
    for batch in data:
        submit(batch)
    check(lab.drain(75) == {'completed': 10}, '升级后未排空')
    after, delivered = snapshot(lab, (3, 7))
    check([(a, j) for a, j, *_ in before] == [(a, j) for a, j, *_ in after], '实例或派发 ID 改变')
    check(tickets.items() <= delivered.items(), '工单状态、修订、摘要或正文改变')
    check(lab.get('worker', path).raise_for_status().json() == history, '已结工单改变')
    check(lab.get('checkout', path).status_code == 404, '越权读取工单')
    check([mode for jid, mode, _ in proxy.attempts if jid == lost[0]] == ['hold_receipt', 'ok'],
          '丢回执任务未按原 ID 重投一次')
    with lab.database() as conn:
        check(not conn.execute('SELECT 1 FROM opspilot_control.events LIMIT 1').fetchone(), '补建了事件')
    with lab.database('incident') as conn:
        check(not conn.execute('SELECT 1 FROM event_ticket_links LIMIT 1').fetchone(), '补写了工单关联')
    result, _ = lab.audit(wanted)
    baseline = json.loads((ROOT / 'fixtures/v12/expected.json').read_bytes())['smoke']
    for key in ('instances', 'new_jobs', 'tickets', 'skips', 'mismatch'):
        check(result[key] == baseline[key], f'对账差异 {key}')
    for key in ('input', 'expected'):
        raw = (lab.out / f'{key}.json').read_text(encoding='utf-8').encode()
        result[key + '_sha256'] = hashlib.sha256(raw).hexdigest()
        check(result[key + '_sha256'] == baseline[key + '_sha256'], f'基线不符 {key}')
    check(result['delivered'] == 10 and result['dispatch_attempts'] == 11, '重投次数不符')
    return dict(result, baseline=BASELINE, notifications_per_pass=sum(len(rows) for _, rows in data),
                preserved_tickets=len(tickets), lost_receipts=len(lost), outcome='passed')


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    out = ROOT / 'output' / ('opspilot-t01-' + datetime.now().strftime('%Y%m%d-%H%M%S-') + secrets.token_hex(2))
    out.mkdir(parents=True)
    print(out, flush=True)
    (ROOT / 'tmp').mkdir(exist_ok=True)
    with ExitStack() as stack:
        home = Path(stack.enter_context(TemporaryDirectory(dir=ROOT / 'tmp', prefix='qa-t01-')))
        previous = build_v11(home / 'v11')
        current = build(home, out)
        servers = stack.enter_context(resources(False))
        lab = Lab(stack, servers, previous, out, dict(OPSPILOT_ALERT_BATCH_WRITE='true',
                                                      OPSPILOT_DISPATCH_WORKERS='2',
                                                      OPSPILOT_DISPATCH_PER_ROUTE='1',
                                                      OPSPILOT_HOTSPOT_MODE='off'))
        result = replay(lab, current)
        result['build'] = hashlib.sha256(current.read_bytes()).hexdigest()
    save(out / 'summary.json', result)
    print(json.dumps(result))


if __name__ == '__main__':
    main()

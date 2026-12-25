"""T10 全链路联合诊断。使用演练专用的本机离线适配器。"""
from scripts.rehearse_v1 import save, wait
from benchmarks.alerts.checks import check
from .lab import policy, rules
from .replay import Replay, recover, signal, write


def immutable(lab, current):
    from incidents.contracts import IncidentCreate
    path = lab.web+'/api/v1/incidents/'+current['id']
    base = {name: current[name] for name in IncidentCreate.model_fields if name in current}

    def change(**fields):
        return lab.client.patch(path, headers=lab.headers['worker'],
                                json=dict(revision=current['revision'], changes=dict(base, **fields)))
    for patch in (dict(service='checkout'), dict(service_version='v2'), dict(environment='production')):
        answer = change(**patch)
        check(answer.status_code == 409 and answer.json()['detail'] == 'EVENT_SCOPE_IMMUTABLE',
              '事件工单关联范围可被改写')
    updated = change(impact='隔离核查').raise_for_status().json()
    check(updated['impact'] == '隔离核查' and updated['revision'] == current['revision']+1
          and updated['event_id'] == current['event_id'], '允许的编辑丢失原关联')


def t10(suite):
    with suite.trial('T10') as lab:
        trace = Replay(lab)
        rules(lab, [policy(rules=['WorkerDown', 'RecoveryFirst'])])
        lab.start_web()
        lab.start_go()
        batch = [signal(i, 'RecoveryFirst' if i == 24 else None, ns=i,
                        severity='critical' if i == 23 else 'medium') for i in range(1, 26)]
        trace.label(batch, 'evidence', 'threshold')
        trace.send(batch)
        check(lab.drain(20) == {'completed': 1}, '未收到工单回执')
        trace.send([recover(batch[0])])
        event = trace.event()
        path = 'incidents/'+event['incident_id']
        queue = trace.read('diagnosis-queue')['items']
        check(len(queue) == 1 and queue[0]['reason'] == 'NOT_AUTHORIZED' and not queue[0]['reserved'],
              '无授权仍预留模型预算')
        with lab.database('incident') as db:
            check(not db.execute('SELECT 1 FROM research_runs').fetchone(), '无授权启动模型')
        immutable(lab, trace.read(path))
        trace.mark('scope_frozen', protected=['service', 'environment', 'service_version'])
        # Registered, non-fixture incidents require an explicit execution allowance.
        # Suite.trial pins OPSPILOT_DRILL=offline and credentials to the closed local adapter.
        args = dict(request_key='manual-01', execution_mode='live', model_budget=8, tool_budget=12)
        run = write(lab, path+'/diagnoses', args, 202)['run_id']
        check(write(lab, path+'/diagnoses', args, 202)['run_id'] == run, '重复诊断启动新运行')
        report = wait('scripted report', lambda: trace.read('runs/'+run).get('result'), 70)
        save(lab.out/'report.json', report)
        snapshot = report['event_snapshot']
        evidence = [r['payload'] for r in report['evidence'] if r['payload'].get('source_type') == 'event_member']
        counters = sum(len(h['counter_refs']) for h in report['output']['hypotheses'])
        check(len(evidence) == len({r['alert_id'] for r in evidence}) == 20
              and snapshot['omitted_count'] == 5 and snapshot['active_count'] == 24
              and all(row['event_id'] == event['event_id'] and row['event_revision'] == snapshot['revision']
                      and row['alertname'] and row['observed_at'] for row in evidence), '证据不能定位原始信号')
        check(counters > 0 and {row['status'] for row in evidence} == {'resolved', 'firing'}
              and '省略 5' in report['final'] and '恢复状态不一致' in report['final'], '缺少截断或反证说明')
        check(report['repair_eligible'] is False and 'manual_repair' not in report, '事件诊断必须只读')
        extra = signal(26)
        trace.label([extra], 'evidence', 'threshold')
        trace.send([extra, *batch])
        check(trace.read('runs/'+run)['result'] == report and trace.event()['revision'] > snapshot['revision']
              and len(trace.read(path+'/diagnoses')['items']) == 1, '成员更新改写了原结论或重复调用模型')
        current = trace.read(path)
        payload = dict(revision=current['revision'], run_id=run, request_key='resolve-01',
                       confirmed_cause='隔离复盘', resolution='业务已核查')
        write(lab, path+'/resolution', payload, 200)
        check(write(lab, path+'/resolution', payload, 200)['replayed'], '重复结案未复用回执')
        detail = trace.event(event['event_id'])
        check(detail['sealed_at'] and detail['business_status'] == 'resolved' and detail['status'] == 'firing',
              '混淆人工结案与监控恢复')
        result = trace.finish(allow_runs=True)
        check(result['runs'] == result['automatic_records'] == 1 and not result['reserved'], '重复运行或重复预留')
        usage = report['run_summary']
        return dict(**result, run_id=run, report_status=report['status'], counter_refs=counters, sampled=20,
                    omitted=5, model_calls=usage['model_calls'], tool_calls=usage['tool_calls'], paid_calls=0)

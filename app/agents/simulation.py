"""用通用离线脚本替代模型，供验证工作流各阶段能否连通。语义评分单独执行。"""
import json
from langchain_core.messages import AIMessage


class ScriptedModel:
    json_output = True

    def __init__(self, provider, *, deployments=False):
        self.deployments = deployments
        self.provider = provider
        self.reads = 0

    def invoke(self, messages):
        request = json.loads(messages[-1].content)
        stage, payload = request.get('stage'), request.get('input', request)
        if payload.get('challenge_policy_version'):
            value = {'items': [{'target_id': target['id'], 'coverage': 'covered',
                'refs': [next((o['reference_id'] for o in payload.get('reference_options', [])
                    if any(o['evidence_id'] == r['evidence_id'] and o['field_path'] == r['field_path']
                           for r in target.get('refs', []))), 'R1')],
                'reason': '脚本接线控制，不代表来源覆盖或因果判断正确。'}
                for target in payload.get('targets', [])]}
        elif stage == 'revise':
            value = {'items': [], 'withdraw': [], 'gaps': ['脚本不产生语义修订能力。']}
        elif stage == 'investigate':
            capabilities = payload.get('capabilities', {})
            metrics = list(capabilities.get('registered_metrics', {}))
            categories = capabilities.get('registered_log_categories', [])
            if self.reads == 0 and metrics:
                value = {'kind': 'query', 'question': '读取当前登记指标的实际样本',
                         'tool': 'get_service_metrics', 'args': {'metrics': ['api_up'] if self.deployments and 'api_up' in metrics else metrics[:2]}}
            elif self.deployments and self.reads == 1:
                value = {'kind': 'query', 'question': '核对故障窗口内的发布和回退记录',
                         'tool': 'get_recent_changes', 'args': {'category': 'deployment'}}
            elif self.reads <= 1 and categories:
                value = {'kind': 'query', 'question': '读取登记来源记录',
                         'tool': 'get_service_logs', 'args': {'category': categories[0]}}
            else:
                value = {'kind': 'finish', 'question': '免费接线控制结束，判断不代表真实模型能力。'}
            self.reads += 1
        elif stage == 'draft':
            options, sources = payload.get('reference_options', []), payload.get('evidence', [])
            choice = next((r for r in options if r['field_path'] == 'message'), None)
            choice = choice or next((r for r in options if r['field_path'] == 'value'), None)
            releases = {s['evidence_id']: s['payload'] for s in sources
                        if s['payload'].get('source_type') == 'cicd_deployment'}
            refs = [r for r in options if r['field_path'] == 'summary' and r['evidence_id'] in releases]
            api = {s['evidence_id']: s for s in sources if s['payload'].get('metric') == 'api_up'}
            samples = [r for r in options if r['field_path'] == 'value' and r['evidence_id'] in api]
            if self.deployments and samples and not refs:
                samples.sort(key=lambda r: api[r['evidence_id']]['observed_at'])
                failed = next((r for r in samples if api[r['evidence_id']]['payload']['value'] == 0), None)
                selected = [failed, samples[-1]] if failed and failed != samples[-1] else samples[-1:]
                value = {'claims': [{'statement': api[r['evidence_id']]['observed_at'] + ' API 抓取' +
                                     ('成功' if api[r['evidence_id']]['payload']['value'] else '失败'),
                                     'refs': [r['reference_id']], 'level': 'trigger'} for r in selected],
                         'next_steps': [{'action': '独立核对业务库就绪探测与合成任务结果', 'condition': '只读复核',
                                         'refs': [selected[0]['reference_id']]}],
                         'gaps': ['抓取状态不能单独确认业务可用性或故障原因。']}
            elif self.deployments and refs:
                value = {'claims': [{'statement': releases[r['evidence_id']]['summary'],
                                     'refs': [r['reference_id']], 'level': 'trigger'} for r in refs[:2]],
                         'next_steps': [{'action': '比对发布前后的业务样本与依赖探测结果。',
                                         'refs': [refs[0]['reference_id']]}],
                         'gaps': ['时间相关性不能确认根因，需独立核实业务恢复。']}
            elif payload.get('event_context') and not choice:
                by_id = {row['evidence_id']: row for row in sources}
                members = [(o['reference_id'], by_id[o['evidence_id']]['payload']) for o in options
                           if o['field_path'] == 'summary' and by_id[o['evidence_id']]['payload'].get('source_type') == 'event_member']
                if members:
                    first, item = members[0]
                    opposite = [ref for ref, row in members if row['status'] != item['status']]
                    value = {'claims': [{'statement': '主告警所示监控状态为' + item['summary'],
                                         'refs': [first], 'counter_refs': opposite[:1], 'level': 'trigger'}],
                             'next_steps': [{'action': '人工核对监控状态与服务实际可用性。',
                                             'refs': [ref for ref, _ in members[:3]]}],
                             'gaps': ['脚本只验证成员引用和反证路径，尚无独立根因结论。']}
                else:
                    value = {'claims': [], 'next_steps': [], 'gaps': ['缺少可核查的事件成员。']}
            elif choice:
                source = next(s for s in sources if s['evidence_id'] == choice['evidence_id'])
                source_value = source['payload'].get(choice['field_path'])
                value = {'claims': [{'statement': '当前来源记录：' + str(source_value)[:220],
                                    'refs': [choice['reference_id']], 'level': 'mechanism'}],
                         'next_steps': [{'action': '人工核对报告现象与实际业务请求结果，记录能够支持或收窄判断的样本。',
                                         'condition': '保持工单范围和既有只读权限', 'refs': [choice['reference_id']]}],
                         'gaps': ['脚本控制的判断只验证接线，不代表模型语义质量。']}
            else:
                value = {'claims': [], 'next_steps': [], 'gaps': ['没有取得可引用观测。']}
        else:
            targets, options = payload.get('targets', []), payload.get('reference_options', [])
            items = []
            for target in targets:
                refs = target.get('refs', [])
                option = next((o for o in options if any(o['evidence_id'] == r['evidence_id'] and o['field_path'] == r['field_path'] for r in refs)), None)
                verdict = ({'decision': 'appropriate' if option else 'insufficient'} if target['id'].startswith('A')
                           else {'relation': 'supported' if option else 'insufficient'})
                items.append({'target_id': target['id'], **verdict,
                              'refs': [option['reference_id']] if option else [],
                              'issue': '脚本接线控制；这不是语义准确率证据。'})
            value = {'items': items}
        return AIMessage(content=json.dumps(value, ensure_ascii=False), response_metadata={'finish_reason': 'stop'})


def scripted_model(provider):
    return ScriptedModel(provider)

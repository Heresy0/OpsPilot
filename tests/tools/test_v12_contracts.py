"""固定样本与人工标注之间的对应关系。此处不实现聚合算法。"""
import hashlib
import json
from pathlib import Path
import unittest

from benchmarks.alerts.replay import batches, expected


ROOT = Path(__file__).resolve().parents[2] / 'fixtures/v12'


def sample(name):
    return json.loads((ROOT / f'{name}.json').read_text(encoding='utf-8'))


class V12ContractTests(unittest.TestCase):
    def test_v11_smoke_input_and_oracle_match_baseline(self):
        smoke = sample('expected')['smoke']
        data = batches('mixed', smoke['entries'], smoke['batch'], smoke['seed'])
        wanted = expected(data)
        self.assertEqual(len(wanted), smoke['instances'])
        self.assertEqual(sum(job for _, job in wanted.values()), smoke['new_jobs'])
        for key, rows in [('input', data), ('expected', list(wanted.items()))]:
            raw = json.dumps(rows, indent=2, ensure_ascii=False).encode()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), smoke[f'{key}_sha256'])

    def test_indexing_labels_and_delivery_snapshot(self):
        data, labels, wire = sample('inputs'), sample('expected'), sample('contracts')
        alerts, batches_in = data['alerts'], data['notifications']
        self.assertEqual([(b['alert'], b['status'], b['count']) for b in batches_in], [
            ('A', 'firing', 1), ('A', 'firing', 20), ('B', 'firing', 1), ('A', 'resolved', 1),
            ('B', 'resolved', 1), ('C', 'firing', 1), ('D', 'firing', 1)])
        self.assertEqual(alerts['A']['fingerprint'], alerts['C']['fingerprint'])
        self.assertNotEqual(alerts['A']['starts_at'], alerts['C']['starts_at'])
        self.assertIn(alerts['D']['alertname'], data['registered_rules'])
        self.assertNotIn(alerts['D']['alertname'], data['policy']['rules'])
        e1 = labels['events']['E1']
        self.assertEqual(e1['members'], ['A', 'B'])
        self.assertEqual(labels['events']['E2']['members'], ['C'])
        self.assertEqual(labels['standalone']['D'], {'event': None, 'job': 'J2'})
        self.assertEqual([(r['event'], r['active'], r['total'], r['new_job'])
                          for r in labels['after_each_batch']], [
            ('E1', 1, 1, None), ('E1', 1, 1, None), ('E1', 2, 2, 'J1'), ('E1', 1, 2, None),
            ('E1', 0, 2, None), ('E2', 1, 1, None), (None, None, None, 'J2')])
        detail, delivery = wire['detail'], wire['event']
        self.assertEqual(detail['policy_snapshot'], data['policy'])
        self.assertEqual(detail['status'], e1['status'])
        self.assertEqual(detail['business_status'], e1['ticket_status'])
        members = dict(zip(e1['members'], wire['members']['items'], strict=True))
        for name, member in members.items():
            self.assertEqual({key: member[key] for key in alerts[name]}, alerts[name])
            restore = next(b for b in batches_in if b['alert'] == name and b['status'] == 'resolved')
            self.assertEqual(member['ends_at'], restore['ends_at'])
        self.assertEqual(detail['trigger_alert_id'], members[e1['trigger']]['alert_id'])
        route = {k: data['route'][k] for k in ('service', 'environment', 'service_version')}
        self.assertEqual(delivery['request'], {
            **route, **alerts[e1['trigger']], 'event_id': detail['event_id'],
            'event_revision': 2, 'ticket_reason': 'threshold',
        })
        for case in (wire['legacy'], delivery):
            self.assertEqual(case['receipt'], {'incident_id': case['incident_id']})

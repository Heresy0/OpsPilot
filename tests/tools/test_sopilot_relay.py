import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts.sopilot_relay import selected, sync, timestamp


class RelayTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)/'state.json'
        self.route = dict(rules=['IndexingWorkerUnavailable'], label_service='sopilot-tokyo')
        self.alert = dict(labels=dict(alertname='IndexingWorkerUnavailable', environment='tokyo',
                                      job='tokyo-index-worker', severity='critical'),
                          status={'state':'active'}, startsAt='2026-12-01T00:00:00.123Z',
                          fingerprint='0123456789abcdef', annotations={'ignored':'private'})
        self.sent = []

    def step(self, alerts, second, state='inactive', health='ok', evaluation=None, deliver=None):
        stamp = '2026-12-01T00:01:%02dZ'
        rules = {'IndexingWorkerUnavailable':dict(state=state, health=health,
                 lastEvaluation=stamp % (second if evaluation is None else evaluation))}
        return sync(self.path, alerts, rules, self.route, deliver or self.sent.append, timestamp(stamp % second))

    def test_selected_only_accepts_registered_active_sources(self):
        for update in [dict(environment='elsewhere'), dict(job='other'), dict(service='other'), dict(alertname='Other')]:
            value = dict(self.alert, labels={**self.alert['labels'], **update})
            self.assertFalse(selected([value],self.route)[1])
        self.assertFalse(selected([dict(self.alert,status={'state':'suppressed'})],self.route)[1])
        self.assertRaises(ValueError, selected, None, self.route)

    def test_replay_keeps_identity_and_resolution_requires_fresh_health(self):
        def disconnected(alert):
            self.sent.append(alert)
            raise ConnectionError()
        with self.assertRaises(ConnectionError):
            self.step([self.alert], 0, deliver=disconnected)
        self.step([self.alert], 1)
        self.step([self.alert], 2)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[0], self.sent[1])
        self.assertNotIn('annotations',self.sent[0])
        self.step([], 3, state='firing')
        self.step([], 4, health='err')
        self.step([dict(self.alert,status={'state':'suppressed'})], 5)
        self.step([], 6)
        self.step([], 7, evaluation=6)
        self.assertEqual(len(self.sent), 2)
        self.step([], 8)
        self.assertEqual(self.sent[-1]['status'], 'resolved')
        self.assertEqual(self.sent[-1]['startsAt'], self.alert['startsAt'])
        self.assertEqual(json.loads(self.path.read_text()), {})

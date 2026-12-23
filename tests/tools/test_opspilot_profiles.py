"""用隔离材料验证多服务登记、工作台建单和凭据隔离。"""
import json
import os
from pathlib import Path
import secrets
import shutil
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app_main import create_app
from deploy.cloud import release
from deploy.cloud.prepare import prepare
from providers.operations import bridge_routes
from providers.registry import ServiceRegistry
from scripts import opspilot_profiles as profiles, opspilot_tunnel
from storage.runs import MemoryRunStore
from tests.support import TestConfig
from workflow.dependencies import get_workflow_service
from workflow.service import WorkflowService


ROOT = Path(__file__).resolve().parents[2]


def save(path, obj):
    path.write_text(json.dumps(obj), encoding='utf-8')


def credentials(keys):
    return {k: secrets.token_hex(32) for k in keys}


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.site = self.tmp/'site'
        shutil.copytree(ROOT/'deploy/profiles', self.site, ignore=shutil.ignore_patterns('secrets'))
        self.target = self.tmp/'generated'
        self.target.mkdir()
        (self.site/'secrets').mkdir()
        self.settings = profiles.read_json(self.site/'platform.json')
        self.env = {'POSTGRES_DSN': 'test-only'}
        self.enterContext(patch.object(os, 'environ', self.env))
        self.keys = profiles.CONTROL_KEYS

    def configure(self):
        save(self.site/'platform.json', self.settings)
        profiles.configure(self.site, self.target, self.env, self.settings['mode'], '127.0.0.1:18092', 19094)

    def fill(self):
        for name in self.settings['services']:
            save(self.site/'secrets'/(name+'.json'), credentials(self.keys))

    def test_same_rule_two_services_cannot_deliver_for_each_other(self):
        self.fill()
        self.configure()
        service = WorkflowService('unused', config=TestConfig(), store=MemoryRunStore(), checkpoint_recovery=False)
        self.addCleanup(service.close)
        app = create_app()
        app.dependency_overrides[get_workflow_service] = lambda: service
        client = TestClient(app)
        self.addCleanup(client.close)
        self.assertEqual(len(service.bridge_routes), 2)
        for key, row in service.bridge_routes:
            headers = {'Authorization': 'Bearer '+self.env[key]}
            url = '/internal/v1/alert-incidents/'+str(uuid4())
            payload = dict(service=row['service'], environment='staging', service_version='v1', alertname='ApiDown',
                           fingerprint='abc123', starts_at='2026-12-11T13:00:00Z', severity='high')
            other = 'payments' if row['service'] == 'orders' else 'orders'
            self.assertEqual(client.put(url, json=dict(payload, service=other), headers=headers).status_code, 403)
            for _ in range(2):
                response = client.put(url, json=payload, headers=headers)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(url.endswith(response.json()['incident_id']))
        self.assertFalse(service._store.runs)
        self.assertEqual(self.env['OPSPILOT_AUTOMATION_FILE'], '')

    def test_tokyo_relay_keeps_only_its_original_route(self):
        self.settings['include_existing'] = True
        old = dict(tenant_id='lab', service='sopilot-tokyo', environment='production', owner='operator',
                   label_service='sopilot-tokyo', label_environment='tokyo', source='tokyo',
                   prefix='ORIGINAL_', version='v1', rules=['WorkerDown'])
        save(self.site/'routes.json', {'routes': [old]})
        save(self.site/'services.json', {'services': [{'service': 'evidence-only'}]})
        self.env.update({'ORIGINAL_'+k:v for k,v in credentials(self.keys).items()})
        self.env['OPSPILOT_TOKYO_SSH_CONFIG'] = 'test-only'
        self.fill()
        self.configure()
        self.assertEqual(profiles.read_json(self.target/'relay-route.json'), {'routes':[old]})
        self.assertEqual(len(profiles.read_json(self.target/'routes.json')['routes']), 3)
        self.assertEqual(profiles.read_json(self.target/'services.json')['services'][0]['service'], 'evidence-only')
        for value in self.env.values():
            if len(value) == 64:
                self.assertFalse(any(value in f.read_text(encoding='utf-8') for f in self.target.iterdir()))

    def test_missing_or_reused_credentials_do_not_fall_back_to_environment(self):
        self.env.update({'ORDERS_'+k:v for k,v in credentials(self.keys).items()})
        with self.assertRaises(FileNotFoundError):
            self.configure()
        pair = credentials(self.keys)
        for name in self.settings['services']:
            save(self.site/'secrets'/(name+'.json'), pair)
        with self.assertRaisesRegex(ValueError, '重复'):
            self.configure()
        self.assertFalse(list(self.target.iterdir()))

    def test_reject_ambiguous_or_out_of_profile_inputs(self):
        self.fill()
        bad = profiles.read_json(self.site/'services/payments.json')
        for fields in (dict(prefix='ORDERS_'), dict(service='orders'), dict(prefix='OPSPILOT_'),
                       dict(rules=['ApiDown','ApiDown']), dict(unrecognised='field')):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                save(self.site/'services/payments.json', dict(bad, route={**bad['route'], **fields}))
                self.configure()
        self.settings['services'] = ['../orders']
        with self.assertRaisesRegex(ValueError, '文件名'):
            self.configure()
        self.assertFalse(list(self.target.iterdir()))

    def remote(self):
        self.settings = dict(mode='workbench', services=['orders','payments'])
        self.keys = profiles.WORKBENCH_KEYS
        self.fill()

    def test_workbench_validates_all_bindings_and_keeps_tunnel_boundaries(self):
        self.remote()
        self.configure()
        registry = ServiceRegistry.from_environment()
        routes = bridge_routes(registry)
        self.assertEqual(len(routes), 2)
        opspilot_tunnel.validate(registry, routes, '127.0.0.1:18092', 19094)
        self.assertFalse(any(k in self.env for k in ('ORDERS_ALERT_TOKEN', 'PAYMENTS_DEPLOYMENT_TOKEN')))
        with self.assertRaises(ValueError):
            opspilot_tunnel.validate(registry, routes, '127.0.0.1:18092', 19095)

    def test_workbench_rejects_write_tokens_and_local_policies(self):
        self.remote()
        self.settings['automation'] = True
        with self.assertRaisesRegex(ValueError, '自动诊断'):
            self.configure()
        self.settings['automation'] = False
        save(self.site/'secrets/orders.json', credentials(profiles.CONTROL_KEYS))
        with self.assertRaisesRegex(ValueError, '令牌'):
            self.configure()

    def test_legacy_workbench_reads_the_registered_prefix_instead_of_a_fixed_one(self):
        route = profiles.read_json(self.site/'services/orders.json')['route']
        route.update(label_service='orders', label_environment='staging')
        save(self.site/'routes.json', {'routes': [route]})
        keys = {'ORDERS_'+k:v for k,v in credentials(profiles.WORKBENCH_KEYS).items()}
        save(self.site/'bridge.local.json', keys)
        self.assertEqual(set(profiles.workbench_tokens(self.site)), set(keys))
        save(self.site/'bridge.local.json', {**keys, 'ORDERS_ALERT_TOKEN': secrets.token_hex(32)})
        with self.assertRaisesRegex(ValueError, '未授权'):
            profiles.workbench_tokens(self.site)

    def test_no_silent_removal_of_existing_service_registration(self):
        save(self.site/'services.json', {'services': []})
        with self.assertRaisesRegex(ValueError, 'include_existing'):
            self.configure()

    def test_append_to_frozen_cloud_preserves_old_endpoint_and_secrets(self):
        old = self.tmp/'old'
        prepare(old)
        compose = ROOT/'deploy/cloud/compose.yaml'
        with patch.object(release, 'PRIVATE', old), patch.object(release, 'COMPOSE', compose):
            release.freeze()
            frozen = release.frozen()
            self.addCleanup(frozen.chmod, 0o700)
            before = release.route_tokens(frozen, frozen/'compose.yaml')
            self.settings = dict(mode='workbench', services=['orders','payments'], include_existing=True)
            save(self.site/'platform.json', self.settings)
            shutil.copyfile(old/'routes.json', self.site/'routes.json')
            shutil.copyfile(compose.with_name('services.json'), self.site/'services.json')
            _, rows, _ = profiles.load_site(self.site, 'workbench', '127.0.0.1:18092', 19094)
            path = self.tmp/'export.json'
            profiles.write_json(path, {'routes': rows})
            new = self.tmp/'candidate'
            prepare(new, routes=path, extend_from=frozen)
            tokens = release.route_tokens(new, compose)
            self.assertEqual(len(tokens), 18)
            self.assertTrue(before.items() <= tokens.items())
            self.assertEqual((new/'routes.json').read_bytes(), path.read_bytes())
            self.assertNotIn('PG_PASSWORD', (new/'routes.env').read_text())
            self.assertEqual((new/'redis.acl').read_bytes(), (old/'redis.acl').read_bytes())
            self.env.update({k:v for k,v in tokens.items() if k.startswith('DP_') and k[3:] in profiles.WORKBENCH_KEYS})
            for name in self.settings['services']:
                save(self.site/'secrets'/(name+'.json'), {k: tokens[name.upper()+'_'+k] for k in profiles.WORKBENCH_KEYS})
            self.configure()
            self.assertEqual((self.target/'routes.json').read_bytes(), path.read_bytes())
            registry = ServiceRegistry.from_environment()
            opspilot_tunnel.validate(registry, bridge_routes(registry), '127.0.0.1:18092', 19094)
            rows[0]['owner'] = 'other'
            save(path, {'routes': rows})
            with self.assertRaisesRegex(ValueError, '追加'):
                prepare(self.tmp/'bad', routes=path, extend_from=frozen)

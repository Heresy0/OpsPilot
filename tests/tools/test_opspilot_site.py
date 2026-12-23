"""Check the Windows installation settings without reading the live site."""
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from scripts import opspilot_site
from scripts.opspilot_site import init_observer, receiver_settings


class SiteConfigTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / 'tmp' / 'opspilot-v1'
        self.home.mkdir(parents=True)
        self.config = self.root / 'config' / 'sopilot'
        self.enterContext(patch.multiple(opspilot_site, ROOT=self.root, HOME=self.home))
        self.enterContext(patch.object(os, 'environ', {}))
        names = ('ALERT', 'BRIDGE', 'ALERT_READ', 'DEPLOYMENT_READ', 'DEPLOYMENT', 'RETRY')
        self.site = dict(workbench_dsn='workbench', control_dsn='control', ssh_config='ssh',
                         tokens={name + '_TOKEN': 'test' for name in names})
        (self.home / 'site.json').write_text(json.dumps(self.site))

    def test_existing_installation_keeps_legacy_paths(self):
        (self.root / 'config' / 'docpilot').mkdir(parents=True)
        self.assertEqual(opspilot_site.environment(), self.home)
        self.assertEqual(os.environ['INCIDENT_AUTH_FILE'], str(self.root / '.auth.local.json'))
        self.assertEqual(os.environ['OPSPILOT_ROUTES_FILE'], str(self.home / 'routes.json'))
        self.assertNotIn('CONFIG_PATH', os.environ)

    def test_partial_config_does_not_pick_up_legacy_site(self):
        self.config.mkdir(parents=True)
        (self.config / 'config.json').write_text('{}')
        with self.assertRaises(FileNotFoundError) as error:
            opspilot_site.environment()
        self.assertEqual(Path(error.exception.filename), self.config / 'site.json')

    def test_config_moves_but_runtime_and_redis_credentials_stay_in_place(self):
        self.config.mkdir(parents=True)
        (self.config / 'site.json').write_text(json.dumps(dict(self.site, control_dsn='new')))
        (self.config / 'config.json').write_text('{}')
        options = dict(release='active', mode='observe', workers=2, batch_write=True)
        (self.config / 'v11.local.json').write_text(json.dumps(options))
        init_observer(self.home)
        config = opspilot_site.environment()
        self.assertEqual(os.environ['OPSPILOT_HOME'], str(self.home))
        self.assertEqual(os.environ['OPSPILOT_CONTROL_DSN'], 'new')
        for key, name in [('CONFIG_PATH', 'config.json'), ('INCIDENT_AUTH_FILE', 'auth.json'),
                          ('OPSPILOT_ROUTES_FILE', 'routes.json'), ('INCIDENT_SERVICES_FILE', 'services.json')]:
            self.assertEqual(os.environ[key], str(self.config / name))
        self.assertEqual(receiver_settings(self.home, 'active', config)['OPSPILOT_HOTSPOT_MODE'], 'observe')
        self.assertEqual(receiver_settings(self.home, 'older', config)['OPSPILOT_HOTSPOT_MODE'], 'off')


class SiteObserverTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.release = '1' * 32

    def configure(self, **updates):
        options = dict(release=self.release, mode='observe', workers=2, batch_write=True)
        options.update(updates)
        (self.home / 'v11.local.json').write_text(json.dumps(options), encoding='utf-8')

    def test_unconfigured_site_and_rolled_back_release_do_not_open_secrets(self):
        original = receiver_settings(self.home, self.release)
        self.assertEqual(original['OPSPILOT_HOTSPOT_MODE'], 'off')
        self.assertEqual(original['OPSPILOT_REDIS_URL'], '')
        self.configure()
        self.assertEqual(receiver_settings(self.home, '2' * 32), original)
        self.assertEqual(receiver_settings(self.home, None), original)

    def test_observation_is_local_and_limited_to_simulated_permits(self):
        init_observer(self.home)
        self.configure()
        env = receiver_settings(self.home, self.release)
        self.assertEqual(env['OPSPILOT_HOTSPOT_MODE'], 'observe')
        self.assertEqual(env['OPSPILOT_DISPATCH_WORKERS'], '2')
        self.assertEqual(env['OPSPILOT_ALERT_BATCH_WRITE'], 'true')
        self.assertEqual(env['OPSPILOT_SERVICE_MAX_AUTO_PENDING'], '0')
        url = urlsplit(env['OPSPILOT_REDIS_URL'])
        self.assertEqual((url.scheme, url.hostname, url.port, url.username), ('redis', '127.0.0.1', 16379, 'opspilot'))
        acl = (self.home / 'redis' / 'redis.acl').read_text(encoding='ascii')
        self.assertNotIn(url.password, acl)
        self.assertIn('#' + hashlib.sha256(url.password.encode('ascii')).hexdigest(), acl)
        patterns = [v for v in acl.split() if v.startswith('~')]
        self.assertEqual(patterns, ['~ops:v11:stats:*', '~ops:v11:dispatch:sopilot-local:*:observe'])
        with self.assertRaises(FileExistsError):
            init_observer(self.home)
        self.assertEqual(receiver_settings(self.home, self.release), env)

    def test_site_can_disable_observation_and_resume_serial_dispatch(self):
        self.configure(mode='off', workers=None, batch_write=False)
        env = receiver_settings(self.home, self.release)
        self.assertEqual(env['OPSPILOT_HOTSPOT_MODE'], 'off')
        self.assertEqual(env['OPSPILOT_DISPATCH_WORKERS'], '')
        self.assertEqual(env['OPSPILOT_ALERT_BATCH_WRITE'], 'false')

    def test_invalid_values_do_not_enable_enforcement_or_inject_a_redis_url(self):
        for values in ({'mode':'enforce'}, {'workers':0}, {'workers':True}, {'workers':65}, {'batch_write':'false'}):
            self.configure(**values)
            with self.subTest(values=values), self.assertRaises(ValueError):
                receiver_settings(self.home, self.release)
        init_observer(self.home)
        self.configure()
        (self.home / 'redis' / 'observer.password').write_text('x@untrusted-host', encoding='ascii')
        with self.assertRaisesRegex(ValueError, 'invalid observer credential'):
            receiver_settings(self.home, self.release)

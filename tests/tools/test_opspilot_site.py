"""Check the Windows installation settings without reading the live site."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import urlsplit

from scripts.opspilot_site import init_observer, receiver_settings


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

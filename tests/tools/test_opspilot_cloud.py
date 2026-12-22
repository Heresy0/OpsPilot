"""云端切换只接受宿主机明确批准的摘要。"""
import hashlib
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from deploy.cloud import release
from scripts import opspilot_tunnel


class CloudTests(TestCase):
    def test_approval_and_rollback(self):
        old, new = ['sha256:'+letter*64 for letter in 'ab']
        compose = Path(release.__file__).with_name('compose.yaml')
        request = dict(revision='f'*40, config=hashlib.sha256(compose.read_bytes()).hexdigest(),
                       digest=new, current=old)
        with patch.object(release, 'COMPOSE', compose):
            release.validate(request, request)
            for bad in ({}, dict(request, current=new), dict(request, command='other'),
                        dict(request, digest='latest'), dict(request, config='0'*64)):
                with self.assertRaises(RuntimeError):
                    release.validate(bad, request)
        switches = []

        def docker(*args, image=None):
            if args[0] == 'exec':
                return '{1,2,3}'
            if args[0] == 'config':
                control = dict(image=release.REPO+image, environment=dict(OPSPILOT_HOTSPOT_MODE='observe',
                               OPSPILOT_BRIDGE_URL='http://10.253.113.1:25175'))
                return json.dumps(dict(name='opspilot-cloud', services=dict(control=control),
                                       networks=dict(monitor=dict(name='opspilot-monitor'))))
            if args[0] == 'inspect':
                return json.dumps([dict(Config=dict(Env=['OPSPILOT_HOTSPOT_MODE=observe',
                                  'OPSPILOT_BRIDGE_URL=http://10.253.113.1:25175']))])
            if args[0] == 'image':
                return 'linux/amd64 '+request['revision']
            if args[-1] == '--schema-version':
                return '3'
            if args[0] == 'up':
                self.assertIn('--no-deps', args)
                self.assertEqual(args[-1], 'control')
                switches.append(image)

        with patch('subprocess.run', return_value=release.subprocess.CompletedProcess([], 0)), \
                patch.object(release, 'run', side_effect=docker), patch.object(
                release, 'probe', side_effect=[None, RuntimeError('unhealthy'), None]):
            with self.assertRaisesRegex(RuntimeError, 'unhealthy'):
                release.deploy(request)
        self.assertEqual(switches, [new, old])
        with patch.object(release, 'run', return_value='{1,2,3,4}') as run:
            with self.assertRaisesRegex(RuntimeError, '不兼容'):
                release.deploy(request)
            self.assertEqual(run.call_count, 1)

    def test_tunnel_rejects_wildcard_and_resident_ports(self):
        with patch.dict('os.environ', OPSPILOT_SSH_HOST='192.0.2.2'):
            for addr in ['0.0.0.0:18092', '127.0.0.1:8091', '127.0.0.1:15175']:
                with self.assertRaisesRegex(ValueError, '回环'):
                    opspilot_tunnel.command(Path('.'), 15175, addr, 19094)
            with patch.dict('os.environ', OPSPILOT_GATEWAY='0.0.0.0'):
                with self.assertRaisesRegex(ValueError, '网关'):
                    opspilot_tunnel.command(Path('.'), 15175, '127.0.0.1:18092', 19094)

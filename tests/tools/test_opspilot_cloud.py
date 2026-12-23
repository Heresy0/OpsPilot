"""云端切换只接受宿主机明确批准的摘要。"""
import hashlib
import json
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from deploy.cloud import release
from deploy.cloud.prepare import prepare
from scripts import opspilot_tunnel


class CloudTests(TestCase):
    def test_legacy_compose_keeps_its_original_five_files_and_credentials(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        private = root/'private'
        prepare(private)
        compose = root/'compose.yaml'
        compose.write_text('services: {}\n')
        tokens = (private/'routes.env').read_bytes()
        with (private/'cloud.env').open('ab') as env:
            env.write(tokens)
        with patch.object(release, 'PRIVATE', private), patch.object(release, 'COMPOSE', compose):
            digest = release.freeze()
            self.addCleanup(release.frozen().chmod, 0o700)
            request = dict(config=digest, compose=hashlib.sha256(compose.read_bytes()).hexdigest())
            release.verify_files(request)
            self.assertFalse((release.frozen()/'routes.env').exists())
            self.assertEqual(len(release.route_tokens(release.frozen(), compose)), 6)

    def test_cloud_token_file_cannot_override_platform_settings(self):
        private = Path(self.enterContext(tempfile.TemporaryDirectory()))/'private'
        prepare(private)
        compose = Path(release.__file__).with_name('compose.yaml')
        with (private/'routes.env').open('a') as env:
            env.write('OPSPILOT_EVENT_MODE=active\n')
        with patch.object(release, 'PRIVATE', private), patch.object(release, 'COMPOSE', compose):
            with self.assertRaisesRegex(RuntimeError, '凭据'):
                release.freeze()
            self.assertFalse(release.frozen().exists())

    def approved(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))/'private'
        self.enterContext(patch.object(release, 'PRIVATE', folder))
        self.enterContext(patch.object(release, 'COMPOSE', Path(release.__file__).with_name('compose.yaml')))
        prepare(folder)
        config = release.freeze()
        self.addCleanup(release.frozen().chmod, 0o700)
        return dict(revision='f'*40, compose=hashlib.sha256(release.COMPOSE.read_bytes()).hexdigest(),
                    config=config, digest='sha256:'+'b'*64, current='sha256:'+'a'*64)

    def test_approval_rejects_drift(self):
        request = self.approved()
        release.validate(request, request)
        for bad in ({}, dict(request, current=request['digest']), dict(request, command='other'),
                    dict(request, digest='latest'), dict(request, config='0'*64)):
            with self.assertRaises(RuntimeError):
                release.validate(bad, request)
        for name in ('routes.json', 'events.json', 'cloud.env', 'routes.env'):
            path = release.PRIVATE/name
            original = path.read_bytes()
            path.chmod(0o600)
            if name == 'routes.json':
                data = json.loads(original)
                data['routes'][0]['rules'].pop()
                path.write_text(json.dumps(data))
            elif name == 'events.json':
                data = json.loads(original)
                data['routes'][0]['policies'][0]['window_seconds'] = 240
                path.write_text(json.dumps(data))
            else:
                path.write_bytes(original + b'PRIVATE_DIR=/other\n')
            with self.assertRaisesRegex(RuntimeError, '主机配置'):
                release.validate(request, request)
            path.write_bytes(original)
        with self.assertRaises(FileExistsError):
            release.freeze()

    def test_mounts_and_rollback(self):
        request = self.approved()
        old, new = request['current'], request['digest']
        env = dict(OPSPILOT_HOTSPOT_MODE='observe', OPSPILOT_BRIDGE_URL='http://10.253.113.1:25175',
                   OPSPILOT_ROUTES_FILE='/etc/routes.json', OPSPILOT_EVENT_RULES_FILE='/etc/events.json')
        env.update(release.route_tokens(release.frozen(), release.frozen()/'compose.yaml'))
        volumes = release.manifest()['mounts']
        live = [dict(Type='bind', Source=v['source'], Destination=v['target'], RW=False) for v in volumes]
        switches = []

        def docker(*args, image=None):
            if args[0] == 'exec':
                return '{1,2,3}'
            if args[0] == 'config':
                control = dict(image=release.REPO+image, environment=env, volumes=volumes)
                return json.dumps(dict(name='opspilot-cloud', services=dict(control=control),
                                       networks=dict(monitor=dict(name='opspilot-monitor'))))
            if args[0] == 'inspect':
                return json.dumps([dict(Config=dict(Env=[f'{k}={v}' for k, v in env.items()]), Mounts=live)])
            if args[0] == 'image':
                return 'linux/amd64 '+request['revision']
            if args[-1] == '--schema-version':
                return '3'
            if args[0] == 'up':
                self.assertIn('--no-deps', args)
                self.assertEqual(args[-1], 'control')
                switches.append(image)

        def probe(image):
            if image == new:
                # 切换失败后即使源文件变动也只能使用上一个健康版本的冻结配置。
                route = release.PRIVATE/'routes.json'
                route.chmod(0o600)
                route.write_text('{}')
                raise RuntimeError('unhealthy')

        with patch.object(release, 'run', side_effect=docker), patch.object(release, 'probe', side_effect=probe), \
                patch('subprocess.run', return_value=release.subprocess.CompletedProcess([], 0)) as preflight:
            for row, key in ((live[0], 'Source'), (volumes[1], 'source')):
                original = row[key]
                row[key] = '/other'
                with self.assertRaisesRegex(RuntimeError, '挂载'):
                    release.deploy(request)
                row[key] = original
            self.assertFalse(switches)
            with self.assertRaisesRegex(RuntimeError, 'unhealthy'):
                release.deploy(request)
            self.assertEqual(switches, [new, old])
            self.assertEqual(preflight.call_count, 2)
            for call in preflight.call_args_list:
                for mount in live:
                    self.assertIn(f"{mount['Source']}:{mount['Destination']}:ro", call.args[0])
            self.assertEqual(len(json.loads((release.frozen()/'routes.json').read_bytes())['routes'][0]['rules']), 4)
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
